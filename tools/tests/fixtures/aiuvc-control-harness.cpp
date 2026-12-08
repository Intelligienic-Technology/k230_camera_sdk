#include "settings/control.hpp"

#include <algorithm>
#include <array>
#include <cassert>
#include <cstring>
#include <fstream>
#include <iostream>
#include <stdexcept>
#include <string>

using Packet = std::array<uint8_t, 60>;

// Run the production dispatcher over stdio for the Python wire compatibility test.
static int serve(const char *startup_path)
{
    const std::string initial = R"({"model":"original"})";
    const std::string catalog = R"([{"model":"original","label_set_id":"sample","classes":["person","bike","cat"]}])";
    std::string running = initial;
    aiuvc::Control controls(initial, "12345678-1234-1234-1234-123456789abc", [&] { return catalog; },
        [&](const std::string& settings) {
            running = settings;
            return running;
        }, [&] { return running.find("\"broken\"") == std::string::npos ? 1 : -1; },
        [&](const std::string& value) {
            std::ofstream output(startup_path);
            output.exceptions(std::ios::badbit | std::ios::failbit);
            output << value;
        });
    Packet request{}, response{};
    while (std::cin.read(reinterpret_cast<char *>(request.data()), request.size())) {
        controls.exchange(request.data(), response.data());
        std::cout.write(reinterpret_cast<const char *>(response.data()), response.size()).flush();
        controls.advance();
    }
    return std::cin.eof() && !std::cin.gcount() ? 0 : 1;
}

int main(int argc, char **argv)
{
    if (argc == 2)
        return serve(argv[1]);
    std::string active = "old", saved = "old";
    std::string catalog(133, 'c');
    int worker = 0, saves = 0;
    aiuvc::Control controls(active, "12345678-1234-1234-1234-123456789abc", [&] { return catalog; },
        [&](const std::string& value) {
            if (value == "unsupported schema")
                throw aiuvc::SettingsRejected("unsupported config schema_version");
            if (value == "invalid")
                throw std::runtime_error("invalid settings");
            active = value;
            worker = 0;
            return value;
        }, [&] { return worker; }, [&](const std::string& value) {
            saved = value;
            ++saves;
        });
    auto request = [&](uint8_t op, unsigned id, std::string part = "", int off = 0, int total = 0) {
        Packet in{}, out{};
        in[0] = 1; in[1] = op; in[3] = part.size(); in[4] = id;
        in[8] = off; in[9] = off >> 8; in[10] = total; in[11] = total >> 8;
        std::copy(part.begin(), part.end(), in.begin() + 12);
        controls.exchange(in.data(), out.data());
        assert(out[0] == 1 && out[1] == op && out[4] == id);
        return out;
    };
    auto payload = [](const Packet& p) { return std::string(reinterpret_cast<const char *>(&p[12]), p[3]); };
    auto confirmation = [&](bool confirmed) {
        const std::string expected =
            "{\"version\":1,\"session\":\"12345678-1234-1234-1234-123456789abc\",\"firmware_version\":\""
            AIUVC_BUILD_ID "\",\"config_schema_version\":1,\"confirmed\":" +
            std::string(confirmed ? "true}" : "false}");
        std::string document;
        for (unsigned offset = 0; offset < expected.size(); offset += 48) {
            const auto page = request(1, 51, "", offset);
            assert(page[2] == 0);
            document += payload(page);
        }
        assert(document == expected);
    };
    confirmation(false);
    assert(request(6, 90)[2] == 1);
    worker = 1;
    confirmation(true);

    std::string got;
    for (unsigned off = 0; off < catalog.size(); off += 48) {
        const auto page = request(2, 42, "", off);
        assert(page[2] == 0 && page[8] == off && page[10] == catalog.size());
        got += payload(page);
    }
    assert(got == catalog && request(2, 43, "", 48)[2] == 1);
    assert(request(4, 1, "new", 0, 17000)[2] == 1);
    assert(request(4, 1, "ne", 0, 3)[2] == 0);
    assert(request(5, 1)[2] == 1);
    assert(request(4, 1, "w", 2, 3)[2] == 0);
    assert(request(4, 1, "w", 2, 3)[2] == 0);
    assert(request(5, 1)[2] == 2);
    controls.advance();
    assert(active == "new" && request(7, 1)[2] == 2 && request(6, 2)[2] == 1);
    confirmation(false);
    assert(payload(request(3, 50)) == "old");
    worker = 1;
    controls.advance();
    assert(request(7, 1)[2] == 0 && request(5, 1)[2] == 0);
    assert(payload(request(3, 50)) == "new" && saved == "old");
    confirmation(true);
    assert(request(6, 2)[2] == 2);
    controls.advance();
    assert(saved == "new" && request(6, 2)[2] == 0 && saves == 1);
    assert(request(4, 3, "broken-model", 0, 12)[2] == 0 && request(5, 3)[2] == 2);
    controls.advance();
    worker = -1;
    controls.advance();
    controls.advance();
    assert(active == "new" && request(7, 3)[2] == 2);
    confirmation(false);
    worker = 1;
    controls.advance();
    assert(request(7, 3)[2] == 1 && saved == "new" && saves == 1);
    confirmation(true);
    assert(request(7, 88)[2] == 1);

    assert(request(4, 8, "unsupported schema", 0, 18)[2] == 0 && request(5, 8)[2] == 2);
    controls.advance();
    assert(payload(request(7, 8)) == "unsupported config schema_version");
    assert(active == "new" && saved == "new" && saves == 1);
    confirmation(true);

    assert(request(4, 4, "invalid", 0, 7)[2] == 0 && request(5, 4)[2] == 2);
    controls.advance();
    controls.advance();
    worker = -1;
    controls.advance();
    assert(payload(request(7, 4)).find("rollback failed") == 0);
    assert(payload(request(3, 50)) == "new");
    worker = 1;
    confirmation(false);
    assert(request(6, 5)[2] == 1);

    // Reapplying the last confirmed settings recovers a failed rollback.
    assert(request(4, 5, "new", 0, 3)[2] == 0 && request(5, 5)[2] == 2);
    controls.advance();
    worker = 1;
    controls.advance();
    assert(request(7, 5)[2] == 0);
    confirmation(true);
    assert(request(6, 6)[2] == 2);
    worker = -1;
    controls.advance();
    assert(request(7, 6)[2] == 1 && saves == 1);
    confirmation(false);
}
