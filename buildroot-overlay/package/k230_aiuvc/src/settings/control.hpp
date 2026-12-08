#pragma once

#include <cstdint>
#include <functional>
#include <stdexcept>
#include <string>

namespace aiuvc {

// The configure callback throws this only if it rejects settings before
// changing the pipeline.
class SettingsRejected : public std::runtime_error {
public:
    using std::runtime_error::runtime_error;
};

// Owned by the UVC event loop. A timer drives transitions independently of
// capture or USB polling, including after a host disconnect.
class Control {
public:
    // configure returns the canonical settings accepted by the pipeline.
    // readiness is -1 on worker failure, 0 while loading and 1 when ready.
    Control(std::string active, std::string session,
            std::function<std::string()> catalog,
            std::function<std::string(const std::string&)> configure,
            std::function<int()> readiness, std::function<void(const std::string&)> save);
    void exchange(const uint8_t request[60], uint8_t reply[60]) noexcept;
    void advance();
private:
    enum class State { Idle, Apply, Loading, Restore, Restoring, Save };
    bool active_confirmed() const;
    std::string active_, session_, staged_, snapshot_, failure_, candidate_;
    std::function<std::string()> catalog_;
    std::function<std::string(const std::string&)> configure_;
    std::function<int()> readiness_;
    std::function<void(const std::string&)> save_;
    State state_ = State::Idle;
    uint32_t stage_id_ = 0, operation_id_ = 0, snapshot_id_ = 0;
    uint16_t staged_size_ = 0;
    uint8_t operation_ = 0, snapshot_op_ = 0;
    bool confirmed_ = true;
};

} // namespace aiuvc
