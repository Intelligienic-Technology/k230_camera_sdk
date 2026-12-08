#include "settings/control.hpp"
#include "settings/schema.hpp"

#include <algorithm>
#include <cstring>
#include <stdexcept>
#include <utility>

namespace aiuvc {
namespace {
constexpr unsigned Header = 12, Page = 48, Packet = Header + Page;
enum Opcode { Capabilities = 1, Catalog, Active, Stage, Apply, Save, Status };
uint16_t u16(const uint8_t *p) { return p[0] | (unsigned(p[1]) << 8); }
void put16(uint8_t *p, unsigned n) { p[0] = n & 255; p[1] = n >> 8; }

void error_reply(uint8_t *reply, const char *message)
{
    reply[2] = 1;
    const auto length = std::min<size_t>(Page, std::strlen(message));
    reply[3] = length;
    put16(reply + 8, 0);
    put16(reply + 10, length);
    for (size_t i = 0; i < length; ++i) {
        const auto ch = static_cast<unsigned char>(message[i]);
        reply[Header + i] = ch >= 32 && ch < 127 ? ch : '?';
    }
}
} // namespace

Control::Control(std::string active, std::string session, std::function<std::string()> catalog,
                 std::function<std::string(const std::string&)> configure,
                 std::function<int()> readiness, std::function<void(const std::string&)> save)
    : active_(std::move(active)), session_(std::move(session)), catalog_(std::move(catalog)),
      configure_(std::move(configure)), readiness_(std::move(readiness)), save_(std::move(save))
{}

bool Control::active_confirmed() const
{
    return (state_ == State::Idle || state_ == State::Save) && confirmed_ && readiness_() == 1;
}

void Control::exchange(const uint8_t *in, uint8_t *out) noexcept
{
    std::memset(out, 0, Packet);
    out[0] = 1;
    out[1] = in[1];
    std::memcpy(out + 4, in + 4, 4);
    const unsigned op = in[1], count = in[3], offset = u16(in + 8), total = u16(in + 10);
    const uint32_t tx = u16(in + 4) | (uint32_t(u16(in + 6)) << 16);
    try {
        if (in[0] != 1 || in[2] || count > Page || op < Capabilities || op > Status || !tx)
            throw std::runtime_error("invalid protocol header");
        if (op != Stage && (count || total || (op > Active && offset)))
            throw std::runtime_error("unexpected request data");
        if (op <= Active) {
            if (!offset) {
                snapshot_op_ = 0;
                if (op == Capabilities)
                    snapshot_ = "{\"version\":1,\"session\":\"" + session_ +
                                "\",\"firmware_version\":\"" AIUVC_BUILD_ID
                                "\",\"config_schema_version\":" + std::to_string(ConfigSchemaVersion) +
                                ",\"confirmed\":" +
                                (active_confirmed() ? "true}" : "false}");
                else
                    snapshot_ = op == Active ? active_ : catalog_();
                if (snapshot_.size() > UINT16_MAX)
                    throw std::runtime_error("document exceeds protocol limit");
                snapshot_op_ = op;
                snapshot_id_ = tx;
            }
            if (op != snapshot_op_ || tx != snapshot_id_ || offset > snapshot_.size())
                throw std::runtime_error("invalid read cursor; restart at zero");
            const auto bytes = std::min<size_t>(Page, snapshot_.size() - offset);
            out[3] = bytes;
            put16(out + 8, offset);
            put16(out + 10, snapshot_.size());
            std::memcpy(out + Header, snapshot_.data() + offset, bytes);
            return;
        }
        if (op == Status || ((op == Apply || op == Save) && op == operation_ && tx == operation_id_)) {
            if (!operation_ || tx != operation_id_)
                throw std::runtime_error("unknown transaction");
            if (state_ != State::Idle)
                out[2] = 2;
            else if (!failure_.empty())
                error_reply(out, failure_.c_str());
            return;
        }
        if (state_ != State::Idle)
            throw std::runtime_error("another operation is pending");
        if (tx == operation_id_ && operation_)
            throw std::runtime_error("use a fresh transaction");
        if (op == Stage) {
            if (!count || !total || total > 16384 || offset + count > total)
                throw std::runtime_error("invalid settings fragment");
            if (!offset) {
                staged_.clear();
                stage_id_ = tx;
                staged_size_ = total;
            }
            if (tx != stage_id_ || total != staged_size_)
                throw std::runtime_error("wrong staging transaction");
            const char *part = reinterpret_cast<const char *>(in + Header);
            if (offset < staged_.size() && offset + count <= staged_.size() &&
                !staged_.compare(offset, count, part, count))
                return; // Byte-identical retry.
            if (offset != staged_.size())
                throw std::runtime_error("noncontiguous settings fragment");
            staged_.append(part, count);
            return;
        }
        if (op == Apply && (tx != stage_id_ || !staged_size_ || staged_.size() != staged_size_))
            throw std::runtime_error("incomplete settings document");
        if (op == Save && !active_confirmed())
            throw std::runtime_error("active settings are unconfirmed");
        operation_ = op;
        operation_id_ = tx;
        failure_.clear();
        state_ = op == Apply ? State::Apply : State::Save;
        out[2] = 2;
    } catch (const std::exception& error) {
        error_reply(out, error.what());
    }
}

void Control::advance()
{
    try {
        switch (state_) {
        case State::Idle:
            return;
        case State::Apply:
            try {
                candidate_ = configure_(staged_);
                state_ = State::Loading;
            } catch (const SettingsRejected& error) {
                failure_ = error.what();
                state_ = State::Idle;
            }
            return;
        case State::Loading: {
            const int status = readiness_();
            if (status < 0)
                throw std::runtime_error("model initialization failed");
            if (status > 0) {
                active_ = std::move(candidate_);
                confirmed_ = true;
                state_ = State::Idle;
            }
            return;
        }
        case State::Restore:
            configure_(active_);
            state_ = State::Restoring;
            return;
        case State::Restoring: {
            const int status = readiness_();
            if (status == 0)
                return;
            if (status < 0)
                throw std::runtime_error("previous model could not restart");
            confirmed_ = true;
            state_ = State::Idle;
            return;
        }
        case State::Save:
            if (!active_confirmed())
                throw std::runtime_error("active settings are unconfirmed");
            save_(active_);
            state_ = State::Idle;
            return;
        }
    } catch (const std::exception& error) {
        if (state_ == State::Restore || state_ == State::Restoring) {
            failure_ = "rollback failed: " + std::string(error.what());
            confirmed_ = false;
            state_ = State::Idle;
        } else {
            failure_ = error.what();
            state_ = state_ == State::Loading || state_ == State::Apply ? State::Restore : State::Idle;
        }
    }
}
} // namespace aiuvc
