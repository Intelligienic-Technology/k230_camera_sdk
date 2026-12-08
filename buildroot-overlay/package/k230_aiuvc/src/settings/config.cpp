#include "settings/config.hpp"
#include "settings/schema.hpp"

#include <algorithm>
#include <array>
#include <cmath>
#include <fstream>
#include <filesystem>
#include <cstdio>
#include <cerrno>
#include <fcntl.h>
#include <system_error>
#include <sys/stat.h>
#include <unistd.h>
#include <json-c/json.h>
#include <memory>
#include <stdexcept>
#include <string_view>

namespace aiuvc {

std::string read_config(const char *path)
{
    std::ifstream input(path, std::ios::binary);
    std::array<char, 16385> data{};
    if (!input)
        throw std::runtime_error(std::string("cannot open config: ") + path);
    input.read(data.data(), data.size());
    if (input.bad() || input.gcount() == static_cast<std::streamsize>(data.size()))
        throw std::runtime_error("config unreadable or larger than 16 KiB");
    return std::string(data.data(), input.gcount());
}

namespace {

using JsonDocument = std::unique_ptr<json_object, decltype(&json_object_put)>;

std::string json_string(json_object *value, const char *field)
{
    if (!json_object_is_type(value, json_type_string))
        throw std::runtime_error(std::string(field) + " must be a string");
    return {json_object_get_string(value),
            static_cast<size_t>(json_object_get_string_len(value))};
}

bool json_bool(json_object *value, const char *field)
{
    if (!json_object_is_type(value, json_type_boolean))
        throw std::runtime_error(std::string(field) + " must be a boolean");
    return json_object_get_boolean(value);
}

JsonDocument config_document(const std::string& data)
{
    if (data.size() > 16384)
        throw std::runtime_error("config larger than 16 KiB");
    std::unique_ptr<json_tokener, decltype(&json_tokener_free)> parser(
        json_tokener_new(), json_tokener_free);
    if (!parser)
        throw std::runtime_error("cannot allocate JSON parser");
    json_tokener_set_flags(parser.get(), JSON_TOKENER_STRICT | JSON_TOKENER_VALIDATE_UTF8);
    JsonDocument object(
        json_tokener_parse_ex(parser.get(), data.c_str(), data.size() + 1), json_object_put);
    if (json_tokener_get_error(parser.get()) != json_tokener_success ||
        data.find('\0') != std::string::npos ||
        !json_object_is_type(object.get(), json_type_object))
        throw std::runtime_error("config must contain one JSON object");
    return object;
}

std::string document_json(json_object *object)
{
    std::string document = json_object_to_json_string_ext(object, JSON_C_TO_STRING_PLAIN);
    if (document.size() > 16384)
        throw std::runtime_error("canonical settings exceed 16 KiB");
    return document;
}

}  // namespace

Config parse_config(const std::string& data, bool require_complete)
{
    auto object = config_document(data);

    Config config;
    std::string model_id = "yolov8n";
    json_object *classes = nullptr;
    bool specified_classes = false;
    bool versioned = false;
    json_object_object_foreach(object.get(), key, value) {
        const std::string_view field(key);
        if (field == "schema_version") {
            if (!json_object_is_type(value, json_type_int) ||
                json_object_get_int64(value) != ConfigSchemaVersion)
                throw std::runtime_error("unsupported config schema_version");
            versioned = true;
        } else if (field == "model")
            model_id = json_string(value, key);
        else if (field == "classes") {
            specified_classes = true;
            classes = value;
        } else if (field == "confidence_threshold") {
            const auto type = json_object_get_type(value);
            const double threshold = json_object_get_double(value);
            if ((type != json_type_int && type != json_type_double) ||
                !std::isfinite(threshold) || threshold < 0 || threshold > 1)
                throw std::runtime_error("confidence_threshold must be a number from 0 to 1");
            config.threshold = static_cast<float>(threshold);
        } else if (field == "ai_enabled")
            config.ai_enabled = json_bool(value, key);
        else if (field == "overlay_enabled")
            config.overlay_enabled = json_bool(value, key);
        else if (field == "metadata_enabled")
            config.metadata_enabled = json_bool(value, key);
        else
            throw std::runtime_error(std::string("unknown config field: ") + key);
    }

    if (require_complete && json_object_object_length(object.get()) != (versioned ? 7 : 6))
        throw std::runtime_error("apply requires all six settings");
    config.model = k230_ai::load_model("/usr/share/k230-ai", model_id);
    const auto& labels = config.model.labels;
    if (!specified_classes || (json_object_is_type(classes, json_type_string) &&
                               json_string(classes, "classes") == "all")) {
        config.classes.assign(labels.size(), true);
        return config;
    }
    if (!json_object_is_type(classes, json_type_array))
        throw std::runtime_error("classes must be \"all\" or an array of catalog class names");
    config.classes.assign(labels.size(), false);
    for (size_t i = 0; i < json_object_array_length(classes); ++i) {
        const auto name = json_string(json_object_array_get_idx(classes, i), "class name");
        const auto entry = std::find(labels.begin(), labels.end(), name);
        if (entry == labels.end())
            throw std::runtime_error("unknown class for " + model_id + ": " + name);
        config.classes[entry - labels.begin()] = true;
    }
    return config;
}

std::string config_json(const Config& config)
{
    JsonDocument doc(json_object_new_object(), json_object_put);
    auto *root = doc.get();
    json_object_object_add(root, "model", json_object_new_string(config.model.id.c_str()));
    json_object *classes = nullptr;
    if (std::all_of(config.classes.begin(), config.classes.end(), [](bool selected) {return selected;})) {
        classes = json_object_new_string("all");
    } else {
        classes = json_object_new_array();
        for (size_t i = 0; i < config.classes.size(); ++i)
            if (config.classes[i])
                json_object_array_add(classes, json_object_new_string(config.model.labels.at(i).c_str()));
    }
    json_object_object_add(root, "classes", classes);
    json_object_object_add(root, "confidence_threshold", json_object_new_double(config.threshold));
    json_object_object_add(root, "ai_enabled", json_object_new_boolean(config.ai_enabled));
    json_object_object_add(root, "overlay_enabled", json_object_new_boolean(config.overlay_enabled));
    json_object_object_add(root, "metadata_enabled", json_object_new_boolean(config.metadata_enabled));
    return document_json(root);
}

std::string catalog_json()
{
    namespace fs = std::filesystem;
    constexpr auto root = "/usr/share/k230-ai";
    std::vector<std::string> ids;
    for (const auto& entry : fs::directory_iterator(fs::path(root) / "catalog"))
        if (entry.is_regular_file() && entry.path().extension() == ".conf")
            ids.push_back(entry.path().stem().string());
    std::sort(ids.begin(), ids.end());
    std::unique_ptr<json_object, decltype(&json_object_put)> doc(json_object_new_array(), json_object_put);
    for (const auto& id : ids) {
        auto model = k230_ai::load_model(root, id);
        if (!fs::is_regular_file(model.kmodel))
            continue;
        auto *item = json_object_new_object();
        json_object_array_add(doc.get(), item);
        json_object_object_add(item, "model", json_object_new_string(id.c_str()));
        json_object_object_add(item, "label_set_id", json_object_new_string(model.labels_id.c_str()));
        auto *classes = json_object_new_array();
        json_object_object_add(item, "classes", classes);
        for (const auto& name : model.labels)
            json_object_array_add(classes, json_object_new_string(name.c_str()));
    }
    return json_object_to_json_string_ext(doc.get(), JSON_C_TO_STRING_PLAIN);
}

void save_config(const std::string& path, const std::string& document)
{
    auto object = config_document(document);
    JsonDocument version(json_object_new_int(ConfigSchemaVersion), json_object_put);
    if (!version || json_object_object_add(object.get(), "schema_version", version.get()) != 0)
        throw std::runtime_error("cannot write config schema_version");
    version.release();
    const auto bytes = document_json(object.get()) + "\n";

    // Create beside the startup file so replacement is atomic on its filesystem.
    std::string temporary = path + ".XXXXXX";
    int fd = mkstemp(temporary.data());
    if (fd < 0)
        throw std::system_error(errno, std::generic_category(), "create settings file");
    try {
        struct stat original{};
        const mode_t mode = stat(path.c_str(), &original) == 0 ? original.st_mode & 0777 : 0644;
        if (fchmod(fd, mode) < 0)
            throw std::system_error(errno, std::generic_category(), "set settings file mode");
        for (size_t pos = 0; pos < bytes.size();) {
            auto written = write(fd, bytes.data() + pos, bytes.size() - pos);
            if (written < 0 && errno == EINTR)
                continue;
            if (written <= 0)
                throw std::system_error(errno, std::generic_category(), "write settings");
            pos += written;
        }
        if (fsync(fd) < 0)
            throw std::system_error(errno, std::generic_category(), "sync settings");
        int result = close(fd);
        fd = -1;
        if (result < 0 || rename(temporary.c_str(), path.c_str()) < 0)
            throw std::system_error(errno, std::generic_category(), "replace settings");
    } catch (...) {
        if (fd >= 0)
            close(fd);
        unlink(temporary.c_str());
        throw;
    }
    const int dir = open(std::filesystem::path(path).parent_path().c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC);
    if (dir < 0 || fsync(dir) < 0)
        std::perror("k230_aiuvc: settings replaced, directory sync unavailable");
    if (dir >= 0)
        close(dir);
}

}  // namespace aiuvc
