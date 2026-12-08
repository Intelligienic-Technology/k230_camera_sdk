#include "settings/config.hpp"

#include <cassert>
#include <filesystem>
#include <fstream>
#include <stdexcept>

// Exercise the production parser and file writer without the board's model assets.
k230_ai::Model k230_ai::load_model(const std::string&, const std::string& id)
{
    return {id, "", "", "sample", {"person", "cat"}};
}

template<class Action>
static void rejects(Action action)
{
    try {
        action();
    } catch (const std::runtime_error&) {
        return;
    }
    assert(false && "settings unexpectedly accepted");
}

int main(int argc, char **argv)
{
    assert(argc == 3);
    const auto factory = aiuvc::read_config(argv[1]);
    assert(factory.find("\"schema_version\"") != std::string::npos);
    const auto active = aiuvc::config_json(aiuvc::parse_config(factory, true));
    assert(active.find("\"schema_version\"") == std::string::npos);
    assert(aiuvc::config_json(aiuvc::parse_config(active, true)) == active);
    assert(aiuvc::parse_config("{}").model.id == "yolov8n");

    for (const auto value : {"2", "-1", "0", "\"1\"", "1.0", "true", "null", "{}"}) {
        const std::string version = std::string("{\"schema_version\":") + value;
        rejects([&] { aiuvc::parse_config(version + "}"); });
        rejects([&] { aiuvc::parse_config(version + "," + active.substr(1), true); });
    }
    rejects([] { aiuvc::parse_config("{\"schema_version\":1,\"model\":\"yolov8n\"}", true); });
    rejects([] {
        aiuvc::parse_config(
            R"({"schema_version":1,"model":"yolov8n","classes":"all","confidence_threshold":0.35,"ai_enabled":true,"overlay_enabled":true})",
            true);
    });

    const auto startup = std::filesystem::path(argv[2]) / "aiuvc.json";
    { std::ofstream old(startup); old << active; }
    aiuvc::save_config(startup, active);
    const auto saved = aiuvc::read_config(startup.c_str());
    assert(saved.find("\"schema_version\":1") != std::string::npos);
    assert(aiuvc::config_json(aiuvc::parse_config(saved, true)) == active);
    rejects([&] { aiuvc::save_config(startup, "{"); });
    assert(aiuvc::read_config(startup.c_str()) == saved);

    const auto blocked = startup.parent_path() / "blocked";
    std::filesystem::create_directory(blocked);
    rejects([&] { aiuvc::save_config(blocked, active); });
    assert(std::filesystem::is_directory(blocked));
    for (const auto& entry : std::filesystem::directory_iterator(startup.parent_path()))
        assert(entry.path() == startup || entry.path() == blocked);
}
