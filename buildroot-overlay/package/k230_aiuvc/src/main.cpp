#include "camera/pipeline.hpp"
#include "settings/config.hpp"
#include "settings/control.hpp"

#include <cstddef>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fstream>
#include <memory>
#include <signal.h>
#include <stdexcept>
#include <string_view>
#include <sys/signalfd.h>
#include <sys/timerfd.h>
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

extern "C" {
#include <uvcgadget/configfs.h>
#include <uvcgadget/events.h>
#include <uvcgadget/stream.h>
}

namespace {

constexpr auto Camera = "/dev/video1";
constexpr auto Owner = "/usr/bin/k230-camera";

bool send_ready()
{
    const char *name = getenv("NOTIFY_SOCKET");
    if (!name)
        return true;
    sockaddr_un address{};
    const size_t len = std::strlen(name);
    if (len == 0 || len >= sizeof(address.sun_path) || (*name != '/' && *name != '@'))
        return false;
    address.sun_family = AF_UNIX;
    std::memcpy(address.sun_path, name, len + 1);
    if (*name == '@')
        address.sun_path[0] = '\0';
    const auto address_len = offsetof(sockaddr_un, sun_path) + len + (*name == '/');
    const int fd = socket(AF_UNIX, SOCK_DGRAM | SOCK_CLOEXEC, 0);
    if (fd < 0)
        return false;
    constexpr char message[] = "READY=1\nSTATUS=Sensor and MJPEG encoder probed, UVC bound";
    const auto sent = sendto(fd, message, sizeof(message) - 1, MSG_NOSIGNAL,
                             reinterpret_cast<sockaddr *>(&address), address_len);
    close(fd);
    return sent == sizeof(message) - 1;
}

struct EventLoop {
    events base;
    int signals = -1;
    int timer = -1;
    aiuvc::Control *controls = nullptr;
    bool stopping = false;

    EventLoop() { events_init(&base); }
    ~EventLoop()
    {
        events_cleanup(&base);
        if (timer >= 0)
            close(timer);
        if (signals >= 0)
            close(signals);
    }

    bool watch_controls(aiuvc::Control& control)
    {
        controls = &control;
        timer = timerfd_create(CLOCK_MONOTONIC, TFD_NONBLOCK | TFD_CLOEXEC);
        if (timer < 0 || timer >= FD_SETSIZE)
            return false;
        itimerspec interval{};
        interval.it_interval.tv_nsec = interval.it_value.tv_nsec = 100000000;
        if (timerfd_settime(timer, 0, &interval, nullptr) < 0)
            return false;
        events_watch_fd(&base, timer, EVENT_READ, [](void *ctx) {
            auto& loop = *static_cast<EventLoop *>(ctx);
            uint64_t ticks;
            if (read(loop.timer, &ticks, sizeof(ticks)) == sizeof(ticks))
                loop.controls->advance();
        }, this);
        return FD_ISSET(timer, &base.rfds);
    }

    bool watch_signals()
    {
        sigset_t mask;
        sigemptyset(&mask);
        sigaddset(&mask, SIGINT);
        sigaddset(&mask, SIGTERM);
        sigaddset(&mask, SIGCHLD);
        if (sigprocmask(SIG_BLOCK, &mask, nullptr) < 0)
            return false;
        signals = signalfd(-1, &mask, SFD_NONBLOCK | SFD_CLOEXEC);
        if (signals < 0 || signals >= FD_SETSIZE)
            return false;
        events_watch_fd(&base, signals, EVENT_READ, [](void *ctx) {
            auto& loop = *static_cast<EventLoop *>(ctx);
            signalfd_siginfo signal{};
            if (read(loop.signals, &signal, sizeof(signal)) != sizeof(signal))
                return;
            if (signal.ssi_signo == SIGCHLD) {
                int status;
                while (waitpid(-1, &status, WNOHANG) > 0) {
                    if (WIFSIGNALED(status) && WTERMSIG(status) == SIGALRM)
                        std::fprintf(stderr, "k230_aiuvc: inference worker timed out\n");
                }
                return;
            }
            loop.stopping = true;
            events_stop(&loop.base);
        }, this);
        return FD_ISSET(signals, &base.rfds);
    }
};

int serve(const aiuvc::Config& config)
{
    std::unique_ptr<uvc_function_config, decltype(&configfs_free_uvc_function)> function(
        configfs_parse_uvc_function("uvc_g1/functions/uvc.usb0"), configfs_free_uvc_function);
    if (!function)
        throw std::runtime_error("UVC gadget configuration unavailable");
    std::ifstream binding("/sys/kernel/config/usb_gadget/uvc_g1/UDC");
    std::string controller;
    if (!(binding >> controller) || controller != "91500000.usb")
        throw std::runtime_error("UVC gadget is not bound to the camera controller");

    EventLoop loop;
    if (!loop.watch_signals())
        throw std::runtime_error("could not set up shutdown handling");
    aiuvc::Pipeline pipeline(config);
    std::unique_ptr<video_source, decltype(&video_source_destroy)> source(
        vpu_source_create(Camera), video_source_destroy);
    if (!source)
        throw std::runtime_error("could not create VPU source");
    pipeline.attach(source.get());
    if (vpu_source_init(source.get(), &loop.base) < 0)
        throw std::runtime_error("could not watch VPU source");
    std::unique_ptr<uvc_stream, decltype(&uvc_stream_delete)> stream(
        uvc_stream_new(function->video), uvc_stream_delete);
    if (!stream)
        throw std::runtime_error("could not open UVC stream device");
    uvc_stream_watch_progress(stream.get());
    uvc_stream_set_mjpeg_overhead(stream.get(), AIUVC_METADATA_MAX_SEGMENT);
    std::ifstream uuid("/proc/sys/kernel/random/uuid");
    std::string session;
    if (!(uuid >> session) || session.size() != 36)
        throw std::runtime_error("could not generate camera session ID");
    const char *path = getenv("K230_AIUVC_CONFIG_PATH");
    const std::string startup = path ? path : "/etc/k230/aiuvc.json";
    aiuvc::Control controls(aiuvc::config_json(config), session, aiuvc::catalog_json,
        [&](const std::string& document) {
            aiuvc::Config next;
            std::string canonical;
            try {
                next = aiuvc::parse_config(document, true);
                canonical = aiuvc::config_json(next);
            } catch (const std::exception& error) {
                throw aiuvc::SettingsRejected(error.what());
            }
            pipeline.configure(next);
            return canonical;
        }, [&]() {
            switch (pipeline.worker_status()) {
            case AIUVC_METADATA_LOADING: return 0;
            case AIUVC_METADATA_UNAVAILABLE: return -1;
            default: return 1;
            }
        }, [&](const std::string& document) { aiuvc::save_config(startup, document); });
    if (!loop.watch_controls(controls))
        throw std::runtime_error("could not schedule camera control operations");
    uvc_stream_set_ai_control(stream.get(), [](void *context, const uint8_t *request, uint8_t *reply) {
        static_cast<aiuvc::Control *>(context)->exchange(request, reply);
    }, &controls);
    uvc_stream_set_event_handler(stream.get(), &loop.base);
    uvc_stream_set_video_source(stream.get(), source.get());
    if (uvc_stream_init_uvc(stream.get(), function.get()) < 0)
        throw std::runtime_error("could not subscribe to UVC events");

    if (!send_ready())
        throw std::runtime_error("could not notify systemd of readiness");
    std::fprintf(stderr, "k230_aiuvc: camera ready (%s), model=%s build=%s\n",
                 vpu_source_is_gc2093(source.get()) ? "GC2093" : "IMX335",
                 config.model.id.c_str(), AIUVC_BUILD_ID);
    pipeline.start_worker();
    events_loop(&loop.base);
    return loop.stopping ? 0 : 1;
}

void usage()
{
    std::fputs("Usage: k230_aiuvc --config FILE | --check-config FILE\n", stderr);
}

}  // namespace

int main(int argc, char **argv)
{
    const std::string_view option = argc > 1 ? argv[1] : "";
    if (argc == 3 && option == "--inference-worker") {
        try {
            _exit(aiuvc::Worker::child_main(argv[2]));
        } catch (const std::exception& error) {
            std::fprintf(stderr, "k230_aiuvc: worker startup: %s\n", error.what());
            _exit(1);
        }
    }
    if (argc == 2 && option == "--help") {
        usage();
        return 0;
    }
    if (argc == 2 && option == "--probe" && geteuid() == 0) {
        // The supervisor bounds this process. Exit directly to release vendor
        // capture and encoder handles even if their teardown would block.
        auto *source = vpu_source_create(Camera);
        _exit(source && vpu_source_probe(source) == 0 ? 0 : 1);
    }
    if (argc != 3 || (option != "--config" && option != "--check-config" &&
                      option != "--run-managed")) {
        usage();
        return 2;
    }
    if (option != "--check-config" && geteuid() != 0) {
        std::fputs("k230_aiuvc: root is required to manage the USB camera\n", stderr);
        return 1;
    }
    if (option == "--run-managed") {
        try {
            return serve(aiuvc::parse_config(argv[2]));
        } catch (const std::exception& error) {
            std::fprintf(stderr, "k230_aiuvc: %s\n", error.what());
            return 1;
        }
    }

    try {
        const auto document = aiuvc::read_config(argv[2]);
        const auto config = aiuvc::parse_config(document);
        if (option == "--check-config") {
            std::printf("Valid AIUVC config for %s\n", config.model.id.c_str());
            return 0;
        }
        char *absolute = realpath(argv[2], nullptr);
        if (!absolute || setenv("K230_AIUVC_CONFIG_PATH", absolute, 1) < 0) {
            free(absolute);
            throw std::runtime_error("could not retain startup settings path");
        }
        free(absolute);
        execl(Owner, Owner, "--aiuvc-managed", document.c_str(),
              "aiuvc-metadata", nullptr);
        std::perror("k230_aiuvc: cannot start camera ownership helper");
        return 1;
    } catch (const std::exception& error) {
        std::fprintf(stderr, "k230_aiuvc: invalid config: %s\n", error.what());
        return 2;
    }
}
