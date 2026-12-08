#include <k230_ai/inference.hpp>

#include <algorithm>
#include <filesystem>
#include <fstream>
#include <map>
#include <set>
#include <stdexcept>
#include <string_view>

namespace k230_ai {
namespace {

bool is_identifier(std::string_view value)
{
    return !value.empty() && value.find_first_not_of(
        "abcdefghijklmnopqrstuvwxyz0123456789_-") == std::string_view::npos;
}

std::filesystem::path relative_asset(const std::string& value)
{
    const std::filesystem::path path(value);
    if (path.empty() || path.is_absolute() ||
        std::find(path.begin(), path.end(), "..") != path.end())
        throw std::runtime_error("invalid catalog asset path: " + value);
    return path;
}

void strip_carriage_return(std::string& line)
{
    if (!line.empty() && line.back() == '\r')
        line.pop_back();
}

}  // namespace

Model load_model(const std::string& catalog_root, const std::string& id)
{
    if (!is_identifier(id))
        throw std::runtime_error("invalid model ID: " + id);

    const std::filesystem::path root(catalog_root);
    const auto entry_path = root / "catalog" / (id + ".conf");
    std::ifstream entry(entry_path);
    if (!entry)
        throw std::runtime_error("cannot open model catalog entry: " + entry_path.string());

    std::map<std::string, std::string> fields;
    std::string line;
    while (std::getline(entry, line)) {
        strip_carriage_return(line);
        if (line.empty() || line.front() == '#')
            continue;
        const auto separator = line.find('=');
        const auto key = line.substr(0, separator);
        if (separator == std::string::npos ||
            (key != "decoder" && key != "kmodel" && key != "labels" && key != "labels_id") ||
            !fields.emplace(key, line.substr(separator + 1)).second)
            throw std::runtime_error("invalid model catalog entry: " + entry_path.string());
    }
    if (entry.bad() || fields.size() != 4)
        throw std::runtime_error("incomplete model catalog entry: " + entry_path.string());

    Model model{id, fields.at("decoder"), (root / relative_asset(fields.at("kmodel"))).string(),
                fields.at("labels_id"), {}};
    if (model.decoder != "yolo_v8" && model.decoder != "yolo_11" && model.decoder != "yolo_26")
        throw std::runtime_error("unknown detector decoder: " + model.decoder);
    if (!is_identifier(model.labels_id))
        throw std::runtime_error("invalid label set ID: " + model.labels_id);

    const auto labels_path = root / relative_asset(fields.at("labels"));
    std::ifstream labels(labels_path);
    if (!labels)
        throw std::runtime_error("cannot open model labels: " + labels_path.string());

    std::set<std::string> seen;
    while (std::getline(labels, line)) {
        strip_carriage_return(line);
        if (line.empty() || !seen.insert(line).second)
            throw std::runtime_error("invalid label in: " + labels_path.string());
        model.labels.push_back(line);
    }
    if (labels.bad() || model.labels.empty())
        throw std::runtime_error("cannot read model labels: " + labels_path.string());
    return model;
}

}  // namespace k230_ai
