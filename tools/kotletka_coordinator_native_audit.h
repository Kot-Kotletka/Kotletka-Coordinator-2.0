#pragma once

#include <memory>
#include <string>
#include <utility>
#include <vector>

namespace kotletka
{
    using AuditFields = std::vector<std::pair<std::wstring, std::wstring>>;

    class NativeAuditLog final
    {
    public:
        NativeAuditLog();
        ~NativeAuditLog();
        NativeAuditLog(const NativeAuditLog&) = delete;
        NativeAuditLog& operator=(const NativeAuditLog&) = delete;

        bool Start(const std::wstring& applicationVersion);
        void Event(
            const std::wstring& event,
            const AuditFields& fields = {}) noexcept;
        void Stop() noexcept;

    private:
        struct Implementation;
        std::unique_ptr<Implementation> implementation_;
    };
}
