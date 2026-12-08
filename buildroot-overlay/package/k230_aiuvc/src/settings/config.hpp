#pragma once

#include <k230_ai/inference.hpp>
#include <vector>

namespace aiuvc {

struct Config {
    k230_ai::Model model;
    std::vector<bool> classes;
    float threshold = 0.35f;
    bool ai_enabled = true;
    bool overlay_enabled = true;
    bool metadata_enabled = true;
};

std::string read_config(const char *path);
Config parse_config(const std::string& data, bool require_complete = false);
std::string config_json(const Config& config);
std::string catalog_json();
void save_config(const std::string& path, const std::string& document);

}  // namespace aiuvc
