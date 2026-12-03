#define NOMINMAX
#include <windows.h>
#include <bcrypt.h>
#include <compressapi.h>
#include <shellapi.h>

#include <algorithm>
#include <array>
#include <cstdint>
#include <cstring>
#include <cwctype>
#include <filesystem>
#include <fstream>
#include <limits>
#include <stdexcept>
#include <string>
#include <string_view>
#include <unordered_set>
#include <vector>

int WINAPI KotletkaCoordinatorRun(
    HINSTANCE instance,
    PWSTR commandLine,
    int showCommand);

namespace
{
    constexpr std::array<unsigned char, 16> BundleMagic{
        'K', 'O', 'T', 'L', 'E', 'T', 'K', 'A',
        '_', 'B', 'U', 'N', 'D', 'L', 'E', 0
    };
    constexpr std::array<unsigned char, 8> ArchiveMagic{
        'K', 'T', 'L', 'A', 'R', '0', '0', '1'
    };
    constexpr std::uint32_t BundleFormatVersion = 1;
    constexpr std::uint32_t BundleCompressionAlgorithm =
        COMPRESS_ALGORITHM_XPRESS_HUFF;
    constexpr std::uint64_t MaximumPayloadBytes = UINT64_C(512) * 1024 * 1024;
    constexpr std::size_t MaximumRetainedRuntimeCaches = 3;
    constexpr std::size_t RuntimeCacheKeyCharacters = 64;
    constexpr wchar_t VerifyArgument[] = L"--kotletka-bundle-verify";

#pragma pack(push, 1)
    struct BundleFooter
    {
        std::array<unsigned char, 16> magic{};
        std::uint32_t version{};
        std::uint32_t algorithm{};
        std::uint64_t compressedSize{};
        std::uint64_t rawSize{};
        std::array<unsigned char, 32> compressedHash{};
        std::array<unsigned char, 32> rawHash{};
    };
#pragma pack(pop)

    static_assert(sizeof(BundleFooter) == 104);

    class UniqueHandle
    {
    public:
        UniqueHandle() = default;
        explicit UniqueHandle(HANDLE value) noexcept : value_(value) {}
        ~UniqueHandle()
        {
            if (value_ && value_ != INVALID_HANDLE_VALUE) CloseHandle(value_);
        }
        UniqueHandle(const UniqueHandle&) = delete;
        UniqueHandle& operator=(const UniqueHandle&) = delete;
        UniqueHandle(UniqueHandle&& other) noexcept : value_(other.release()) {}
        UniqueHandle& operator=(UniqueHandle&& other) noexcept
        {
            if (this != &other)
            {
                if (value_ && value_ != INVALID_HANDLE_VALUE) CloseHandle(value_);
                value_ = other.release();
            }
            return *this;
        }
        HANDLE get() const noexcept { return value_; }
        HANDLE release() noexcept
        {
            const HANDLE value = value_;
            value_ = nullptr;
            return value;
        }
        explicit operator bool() const noexcept
        {
            return value_ && value_ != INVALID_HANDLE_VALUE;
        }

    private:
        HANDLE value_{};
    };

    struct BundleMetadata
    {
        std::filesystem::path executable;
        BundleFooter footer;
        std::uint64_t compressedOffset{};
    };

    struct ArchiveEntry
    {
        std::filesystem::path relative;
        std::uint64_t size{};
        std::array<unsigned char, 32> hash{};
    };

    [[noreturn]] void ThrowLastError(const char* operation)
    {
        throw std::runtime_error(
            std::string(operation) + " failed with error "
            + std::to_string(GetLastError()));
    }

    std::filesystem::path ModulePath()
    {
        std::wstring buffer(32768, L'\0');
        const DWORD length = GetModuleFileNameW(
            nullptr, buffer.data(), static_cast<DWORD>(buffer.size()));
        if (!length || length >= buffer.size()) ThrowLastError("GetModuleFileNameW");
        buffer.resize(length);
        return std::filesystem::path(buffer);
    }

    void ReadAt(
        HANDLE file,
        std::uint64_t offset,
        void* output,
        std::size_t size)
    {
        LARGE_INTEGER position{};
        position.QuadPart = static_cast<LONGLONG>(offset);
        if (!SetFilePointerEx(file, position, nullptr, FILE_BEGIN))
        {
            ThrowLastError("SetFilePointerEx");
        }
        auto* cursor = static_cast<unsigned char*>(output);
        std::size_t remaining = size;
        while (remaining)
        {
            const DWORD chunk = static_cast<DWORD>(std::min<std::size_t>(
                remaining, std::numeric_limits<DWORD>::max()));
            DWORD read{};
            if (!ReadFile(file, cursor, chunk, &read, nullptr) || read != chunk)
            {
                ThrowLastError("ReadFile");
            }
            cursor += read;
            remaining -= read;
        }
    }

    BundleMetadata ReadMetadata()
    {
        BundleMetadata metadata{};
        metadata.executable = ModulePath();
        UniqueHandle file(CreateFileW(
            metadata.executable.c_str(),
            GENERIC_READ,
            FILE_SHARE_READ | FILE_SHARE_DELETE,
            nullptr,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            nullptr));
        if (!file) ThrowLastError("CreateFileW(bundle)");
        LARGE_INTEGER length{};
        if (!GetFileSizeEx(file.get(), &length)) ThrowLastError("GetFileSizeEx");
        if (length.QuadPart < static_cast<LONGLONG>(sizeof(BundleFooter)))
        {
            throw std::runtime_error("bundle footer is missing");
        }
        const std::uint64_t footerOffset = static_cast<std::uint64_t>(
            length.QuadPart - sizeof(BundleFooter));
        ReadAt(file.get(), footerOffset, &metadata.footer, sizeof(metadata.footer));
        if (metadata.footer.magic != BundleMagic
            || metadata.footer.version != BundleFormatVersion
            || metadata.footer.algorithm != BundleCompressionAlgorithm)
        {
            throw std::runtime_error("bundle footer is invalid");
        }
        if (!metadata.footer.compressedSize
            || !metadata.footer.rawSize
            || metadata.footer.compressedSize > MaximumPayloadBytes
            || metadata.footer.rawSize > MaximumPayloadBytes
            || metadata.footer.compressedSize > footerOffset)
        {
            throw std::runtime_error("bundle size is invalid");
        }
        metadata.compressedOffset = footerOffset - metadata.footer.compressedSize;
        return metadata;
    }

    std::array<unsigned char, 32> Sha256(
        const unsigned char* data,
        std::size_t size)
    {
        BCRYPT_ALG_HANDLE algorithm{};
        BCRYPT_HASH_HANDLE hash{};
        DWORD objectLength{};
        DWORD resultLength{};
        NTSTATUS status = BCryptOpenAlgorithmProvider(
            &algorithm, BCRYPT_SHA256_ALGORITHM, nullptr, 0);
        if (status < 0) throw std::runtime_error("BCryptOpenAlgorithmProvider failed");
        status = BCryptGetProperty(
            algorithm,
            BCRYPT_OBJECT_LENGTH,
            reinterpret_cast<PUCHAR>(&objectLength),
            sizeof(objectLength),
            &resultLength,
            0);
        std::vector<unsigned char> object(objectLength);
        if (status >= 0)
        {
            status = BCryptCreateHash(
                algorithm,
                &hash,
                object.data(),
                static_cast<ULONG>(object.size()),
                nullptr,
                0,
                0);
        }
        if (status >= 0)
        {
            std::size_t remaining = size;
            const unsigned char* cursor = data;
            while (remaining && status >= 0)
            {
                const ULONG chunk = static_cast<ULONG>(std::min<std::size_t>(
                    remaining, std::numeric_limits<ULONG>::max()));
                status = BCryptHashData(
                    hash, const_cast<PUCHAR>(cursor), chunk, 0);
                cursor += chunk;
                remaining -= chunk;
            }
        }
        std::array<unsigned char, 32> digest{};
        if (status >= 0)
        {
            status = BCryptFinishHash(
                hash, digest.data(), static_cast<ULONG>(digest.size()), 0);
        }
        if (hash) BCryptDestroyHash(hash);
        BCryptCloseAlgorithmProvider(algorithm, 0);
        if (status < 0) throw std::runtime_error("SHA-256 calculation failed");
        return digest;
    }

    std::wstring Hex(const std::array<unsigned char, 32>& digest)
    {
        constexpr wchar_t alphabet[] = L"0123456789abcdef";
        std::wstring result;
        result.reserve(digest.size() * 2);
        for (const unsigned char value : digest)
        {
            result.push_back(alphabet[value >> 4]);
            result.push_back(alphabet[value & 0x0F]);
        }
        return result;
    }

    std::array<unsigned char, 32> Sha256File(
        const std::filesystem::path& path,
        std::uint64_t expectedSize)
    {
        if (expectedSize > MaximumPayloadBytes
            || expectedSize > static_cast<std::uint64_t>(
                std::numeric_limits<std::size_t>::max()))
        {
            throw std::runtime_error("runtime file size is invalid");
        }
        std::ifstream input(path, std::ios::binary | std::ios::ate);
        if (!input) throw std::runtime_error("runtime file could not be opened");
        const std::streamoff length = input.tellg();
        if (length < 0 || static_cast<std::uint64_t>(length) != expectedSize)
        {
            throw std::runtime_error("runtime file size mismatch");
        }
        input.seekg(0, std::ios::beg);
        std::vector<unsigned char> bytes(static_cast<std::size_t>(expectedSize));
        if (!bytes.empty())
        {
            input.read(
                reinterpret_cast<char*>(bytes.data()),
                static_cast<std::streamsize>(bytes.size()));
            if (!input || static_cast<std::size_t>(input.gcount()) != bytes.size())
            {
                throw std::runtime_error("runtime file could not be read");
            }
        }
        return Sha256(bytes.data(), bytes.size());
    }

    std::vector<unsigned char> ReadCompressedPayload(
        const BundleMetadata& metadata)
    {
        UniqueHandle file(CreateFileW(
            metadata.executable.c_str(),
            GENERIC_READ,
            FILE_SHARE_READ | FILE_SHARE_DELETE,
            nullptr,
            OPEN_EXISTING,
            FILE_ATTRIBUTE_NORMAL,
            nullptr));
        if (!file) ThrowLastError("CreateFileW(payload)");
        std::vector<unsigned char> compressed(
            static_cast<std::size_t>(metadata.footer.compressedSize));
        ReadAt(
            file.get(),
            metadata.compressedOffset,
            compressed.data(),
            compressed.size());
        if (Sha256(compressed.data(), compressed.size())
            != metadata.footer.compressedHash)
        {
            throw std::runtime_error("compressed bundle hash mismatch");
        }
        return compressed;
    }

    std::vector<unsigned char> DecompressPayload(
        const BundleMetadata& metadata,
        const std::vector<unsigned char>& compressed)
    {
        DECOMPRESSOR_HANDLE decompressor{};
        if (!CreateDecompressor(
            metadata.footer.algorithm, nullptr, &decompressor))
        {
            ThrowLastError("CreateDecompressor");
        }
        std::vector<unsigned char> raw(
            static_cast<std::size_t>(metadata.footer.rawSize));
        SIZE_T written{};
        const BOOL decompressed = Decompress(
            decompressor,
            compressed.data(),
            compressed.size(),
            raw.data(),
            raw.size(),
            &written);
        CloseDecompressor(decompressor);
        if (!decompressed || written != raw.size()) ThrowLastError("Decompress");
        if (Sha256(raw.data(), raw.size()) != metadata.footer.rawHash)
        {
            throw std::runtime_error("raw bundle hash mismatch");
        }
        return raw;
    }

    std::uint32_t ReadU32(
        const std::vector<unsigned char>& raw,
        std::size_t& offset)
    {
        if (raw.size() - std::min(raw.size(), offset) < sizeof(std::uint32_t))
        {
            throw std::runtime_error("archive is truncated");
        }
        std::uint32_t value{};
        std::memcpy(&value, raw.data() + offset, sizeof(value));
        offset += sizeof(value);
        return value;
    }

    std::uint64_t ReadU64(
        const std::vector<unsigned char>& raw,
        std::size_t& offset)
    {
        if (raw.size() - std::min(raw.size(), offset) < sizeof(std::uint64_t))
        {
            throw std::runtime_error("archive is truncated");
        }
        std::uint64_t value{};
        std::memcpy(&value, raw.data() + offset, sizeof(value));
        offset += sizeof(value);
        return value;
    }

    std::wstring Utf8ToWide(const unsigned char* data, std::size_t size)
    {
        if (!size || size > static_cast<std::size_t>(std::numeric_limits<int>::max()))
        {
            throw std::runtime_error("archive path length is invalid");
        }
        const int required = MultiByteToWideChar(
            CP_UTF8,
            MB_ERR_INVALID_CHARS,
            reinterpret_cast<const char*>(data),
            static_cast<int>(size),
            nullptr,
            0);
        if (!required) ThrowLastError("MultiByteToWideChar");
        std::wstring value(static_cast<std::size_t>(required), L'\0');
        if (!MultiByteToWideChar(
            CP_UTF8,
            MB_ERR_INVALID_CHARS,
            reinterpret_cast<const char*>(data),
            static_cast<int>(size),
            value.data(),
            required))
        {
            ThrowLastError("MultiByteToWideChar");
        }
        return value;
    }

    std::filesystem::path SafeRelativePath(const std::wstring& value)
    {
        if (value.empty() || value.front() == L'/' || value.find(L'\\') != value.npos
            || value.find(L':') != value.npos
            || value.find_first_of(L"\t\r\n") != value.npos)
        {
            throw std::runtime_error("archive contains an unsafe path");
        }
        std::filesystem::path result;
        std::size_t start{};
        while (start < value.size())
        {
            const std::size_t separator = value.find(L'/', start);
            const std::wstring component = value.substr(
                start,
                separator == value.npos ? value.npos : separator - start);
            if (component.empty() || component == L"." || component == L"..")
            {
                throw std::runtime_error("archive contains path traversal");
            }
            result /= component;
            if (separator == value.npos) break;
            start = separator + 1;
        }
        return result;
    }

    std::wstring ArchivePathKey(const std::filesystem::path& value)
    {
        std::wstring key = value.generic_wstring();
        std::transform(
            key.begin(),
            key.end(),
            key.begin(),
            [](wchar_t character)
            {
                return static_cast<wchar_t>(std::towlower(character));
            });
        return key;
    }

    void WriteFileBytes(
        const std::filesystem::path& path,
        const unsigned char* data,
        std::size_t size)
    {
        std::filesystem::create_directories(path.parent_path());
        UniqueHandle file(CreateFileW(
            path.c_str(),
            GENERIC_WRITE,
            0,
            nullptr,
            CREATE_NEW,
            FILE_ATTRIBUTE_NORMAL,
            nullptr));
        if (!file) ThrowLastError("CreateFileW(extract)");
        std::size_t remaining = size;
        const unsigned char* cursor = data;
        while (remaining)
        {
            const DWORD chunk = static_cast<DWORD>(std::min<std::size_t>(
                remaining, std::numeric_limits<DWORD>::max()));
            DWORD written{};
            if (!WriteFile(file.get(), cursor, chunk, &written, nullptr)
                || written != chunk)
            {
                ThrowLastError("WriteFile");
            }
            cursor += written;
            remaining -= written;
        }
    }

    std::vector<ArchiveEntry> ExtractArchive(
        const std::vector<unsigned char>& raw,
        const std::filesystem::path& destination)
    {
        if (raw.size() < ArchiveMagic.size()
            || !std::equal(ArchiveMagic.begin(), ArchiveMagic.end(), raw.begin()))
        {
            throw std::runtime_error("archive header is invalid");
        }
        std::size_t offset = ArchiveMagic.size();
        const std::uint32_t count = ReadU32(raw, offset);
        if (!count || count > 4096) throw std::runtime_error("archive file count is invalid");
        std::vector<ArchiveEntry> entries;
        entries.reserve(count);
        std::unordered_set<std::wstring> paths;
        for (std::uint32_t index = 0; index < count; ++index)
        {
            const std::uint32_t pathLength = ReadU32(raw, offset);
            const std::uint64_t fileSize64 = ReadU64(raw, offset);
            if (!pathLength || pathLength > 4096
                || fileSize64 > MaximumPayloadBytes
                || offset > raw.size()
                || raw.size() - offset < 32 + pathLength
                || fileSize64 > raw.size() - offset - 32 - pathLength)
            {
                throw std::runtime_error("archive entry is invalid");
            }
            std::array<unsigned char, 32> expectedHash{};
            std::memcpy(expectedHash.data(), raw.data() + offset, expectedHash.size());
            offset += expectedHash.size();
            const std::wstring relativeText = Utf8ToWide(
                raw.data() + offset, pathLength);
            offset += pathLength;
            const std::size_t fileSize = static_cast<std::size_t>(fileSize64);
            if (Sha256(raw.data() + offset, fileSize) != expectedHash)
            {
                throw std::runtime_error("archive entry hash mismatch");
            }
            const std::filesystem::path relative = SafeRelativePath(relativeText);
            const std::wstring normalized = ArchivePathKey(relative);
            if (!paths.insert(normalized).second)
            {
                throw std::runtime_error("archive contains a duplicate path");
            }
            WriteFileBytes(destination / relative, raw.data() + offset, fileSize);
            entries.push_back({ relative, fileSize64, expectedHash });
            offset += fileSize;
        }
        if (offset != raw.size()) throw std::runtime_error("archive has trailing data");
        return entries;
    }

    std::filesystem::path CacheRoot()
    {
        DWORD required = GetEnvironmentVariableW(L"LOCALAPPDATA", nullptr, 0);
        std::wstring root;
        if (required)
        {
            root.resize(required);
            const DWORD copied = GetEnvironmentVariableW(
                L"LOCALAPPDATA", root.data(), required);
            if (!copied || copied >= required) ThrowLastError("GetEnvironmentVariableW");
            root.resize(copied);
        }
        else
        {
            root.resize(MAX_PATH + 1);
            const DWORD copied = GetTempPathW(
                static_cast<DWORD>(root.size()), root.data());
            if (!copied || copied >= root.size()) ThrowLastError("GetTempPathW");
            root.resize(copied);
        }
        return std::filesystem::path(root)
            / L"Kotletka Coordinator 2.0" / L"runtime";
    }

    bool CacheReady(
        const std::filesystem::path& directory,
        const std::wstring& key)
    {
        const auto marker = directory / L"bundle.ready";
        if (!std::filesystem::is_regular_file(marker)) return false;
        std::wifstream input(marker);
        std::wstring stored;
        std::getline(input, stored);
        if (!input || stored != key) return false;
        std::wstring countLine;
        std::getline(input, countLine);
        if (!input || countLine.rfind(L"files\t", 0) != 0) return false;
        std::size_t parsed{};
        std::uint64_t count{};
        try
        {
            count = std::stoull(countLine.substr(6), &parsed, 10);
        }
        catch (...)
        {
            return false;
        }
        if (parsed != countLine.size() - 6 || !count || count > 4096) return false;

        std::unordered_set<std::wstring> paths;
        try
        {
            for (std::uint64_t index = 0; index < count; ++index)
            {
                std::wstring line;
                std::getline(input, line);
                if (!input) return false;
                const std::size_t first = line.find(L'\t');
                const std::size_t second = first == line.npos
                    ? line.npos
                    : line.find(L'\t', first + 1);
                if (first == line.npos || second == line.npos) return false;
                const std::wstring sizeText = line.substr(0, first);
                const std::wstring hashText = line.substr(first + 1, second - first - 1);
                const std::wstring pathText = line.substr(second + 1);
                std::size_t sizeParsed{};
                const std::uint64_t expectedSize = std::stoull(
                    sizeText, &sizeParsed, 10);
                if (sizeParsed != sizeText.size()
                    || hashText.size() != 64
                    || expectedSize > MaximumPayloadBytes)
                {
                    return false;
                }
                const std::filesystem::path relative = SafeRelativePath(pathText);
                const std::wstring normalized = ArchivePathKey(relative);
                if (!paths.insert(normalized).second) return false;
                const std::filesystem::path file = directory / relative;
                if (!std::filesystem::is_regular_file(file)
                    || std::filesystem::file_size(file) != expectedSize
                    || Hex(Sha256File(file, expectedSize)) != hashText)
                {
                    return false;
                }
            }
        }
        catch (...)
        {
            return false;
        }
        std::wstring trailing;
        while (std::getline(input, trailing))
        {
            if (!trailing.empty()) return false;
        }
        try
        {
            std::size_t actualFiles{};
            for (const auto& item : std::filesystem::recursive_directory_iterator(
                    directory,
                    std::filesystem::directory_options::none))
            {
                const DWORD attributes = GetFileAttributesW(item.path().c_str());
                if (attributes == INVALID_FILE_ATTRIBUTES
                    || (attributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0)
                {
                    return false;
                }
                if (item.is_directory()) continue;
                if (!item.is_regular_file()) return false;
                const std::filesystem::path relative =
                    std::filesystem::relative(item.path(), directory);
                if (relative == L"bundle.ready") continue;
                if (paths.find(ArchivePathKey(relative)) == paths.end())
                {
                    return false;
                }
                ++actualFiles;
            }
            return actualFiles == paths.size();
        }
        catch (...)
        {
            return false;
        }
    }

    bool IsRuntimeCacheKey(std::wstring_view value) noexcept
    {
        return value.size() == RuntimeCacheKeyCharacters
            && std::all_of(
                value.begin(), value.end(),
                [](wchar_t character)
                {
                    return (character >= L'0' && character <= L'9')
                        || (character >= L'A' && character <= L'F')
                        || (character >= L'a' && character <= L'f');
                });
    }

    std::wstring RuntimeUseMutexName(const std::wstring& key)
    {
        return L"Local\\KotletkaCoordinator2.RuntimeUse." + key;
    }

    UniqueHandle& RuntimeUseHandle()
    {
        static UniqueHandle handle;
        return handle;
    }

    void HoldRuntimeCache(const std::wstring& key)
    {
        UniqueHandle handle(CreateMutexW(
            nullptr, FALSE, RuntimeUseMutexName(key).c_str()));
        if (!handle) ThrowLastError("CreateMutexW(runtime use)");
        RuntimeUseHandle() = std::move(handle);
    }

    bool RuntimeCacheInUse(const std::wstring& key) noexcept
    {
        UniqueHandle handle(OpenMutexW(
            SYNCHRONIZE, FALSE, RuntimeUseMutexName(key).c_str()));
        if (handle) return true;
        return GetLastError() != ERROR_FILE_NOT_FOUND;
    }

    void PruneRuntimeCaches(
        const std::filesystem::path& root,
        const std::wstring& currentKey) noexcept
    {
        struct Candidate
        {
            std::filesystem::path path;
            std::wstring key;
            std::filesystem::file_time_type lastUse{};
        };

        try
        {
            std::vector<Candidate> candidates;
            for (const auto& item : std::filesystem::directory_iterator(
                    root,
                    std::filesystem::directory_options::skip_permission_denied))
            {
                std::error_code ignored;
                if (!item.is_directory(ignored) || ignored) continue;
                const DWORD attributes = GetFileAttributesW(item.path().c_str());
                if (attributes == INVALID_FILE_ATTRIBUTES
                    || (attributes & FILE_ATTRIBUTE_REPARSE_POINT) != 0)
                {
                    continue;
                }
                const std::wstring key = item.path().filename().wstring();
                if (!IsRuntimeCacheKey(key)) continue;
                const auto lastUse = item.last_write_time(ignored);
                if (ignored) continue;
                candidates.push_back({ item.path(), key, lastUse });
            }
            std::sort(
                candidates.begin(), candidates.end(),
                [](const Candidate& first, const Candidate& second)
                {
                    return first.lastUse > second.lastUse;
                });

            std::size_t retained = 1;
            for (const Candidate& candidate : candidates)
            {
                if (candidate.key == currentKey) continue;
                if (retained < MaximumRetainedRuntimeCaches)
                {
                    ++retained;
                    continue;
                }
                if (RuntimeCacheInUse(candidate.key)) continue;

                const std::wstring extractionMutexName =
                    L"Local\\KotletkaCoordinator2.Bundle."
                    + candidate.key.substr(0, 32);
                UniqueHandle extractionMutex(CreateMutexW(
                    nullptr, FALSE, extractionMutexName.c_str()));
                if (!extractionMutex) continue;
                const DWORD waited = WaitForSingleObject(
                    extractionMutex.get(), 0);
                if (waited != WAIT_OBJECT_0 && waited != WAIT_ABANDONED)
                {
                    continue;
                }
                struct MutexRelease
                {
                    HANDLE value;
                    ~MutexRelease() { ReleaseMutex(value); }
                } release{ extractionMutex.get() };
                if (RuntimeCacheInUse(candidate.key)) continue;

                std::error_code ignored;
                std::filesystem::remove_all(candidate.path, ignored);
            }
        }
        catch (...)
        {
            // Cache rotation is maintenance only and must never prevent the
            // coordinator from opening a verified current runtime.
        }
    }

    std::filesystem::path ActivateRuntimeCache(
        const std::filesystem::path& root,
        const std::filesystem::path& cache,
        const std::wstring& key)
    {
        std::error_code ignored;
        std::filesystem::last_write_time(
            cache, std::filesystem::file_time_type::clock::now(), ignored);
        HoldRuntimeCache(key);
        PruneRuntimeCaches(root, key);
        return cache;
    }

    std::filesystem::path EnsureRuntime()
    {
        const BundleMetadata metadata = ReadMetadata();
        const std::wstring key = Hex(metadata.footer.compressedHash);
        const std::filesystem::path root = CacheRoot();
        const std::filesystem::path cache = root / key;
        std::filesystem::create_directories(root);

        const std::wstring mutexName = L"Local\\KotletkaCoordinator2.Bundle."
            + key.substr(0, 32);
        UniqueHandle mutex(CreateMutexW(nullptr, FALSE, mutexName.c_str()));
        if (!mutex) ThrowLastError("CreateMutexW");
        const DWORD waited = WaitForSingleObject(mutex.get(), 60'000);
        if (waited != WAIT_OBJECT_0 && waited != WAIT_ABANDONED)
        {
            throw std::runtime_error("bundle cache lock timed out");
        }
        struct MutexRelease
        {
            HANDLE value;
            ~MutexRelease() { ReleaseMutex(value); }
        } release{ mutex.get() };

        if (CacheReady(cache, key))
        {
            return ActivateRuntimeCache(root, cache, key);
        }
        std::error_code ignored;
        if (std::filesystem::exists(cache))
        {
            std::filesystem::remove_all(cache, ignored);
            if (std::filesystem::exists(cache))
            {
                throw std::runtime_error("stale runtime cache could not be replaced");
            }
        }
        const std::filesystem::path staging = root / (
            key + L".staging." + std::to_wstring(GetCurrentProcessId())
            + L"." + std::to_wstring(GetTickCount64()));
        if (staging.parent_path() != root)
        {
            throw std::runtime_error("runtime staging path escaped cache root");
        }
        std::filesystem::remove_all(staging, ignored);
        std::filesystem::create_directories(staging);
        try
        {
            const std::vector<unsigned char> compressed =
                ReadCompressedPayload(metadata);
            const std::vector<unsigned char> raw =
                DecompressPayload(metadata, compressed);
            const std::vector<ArchiveEntry> entries = ExtractArchive(raw, staging);
            {
                std::wofstream marker(staging / L"bundle.ready", std::ios::trunc);
                marker << key << L'\n';
                marker << L"files\t" << entries.size() << L'\n';
                for (const ArchiveEntry& entry : entries)
                {
                    marker << entry.size << L'\t' << Hex(entry.hash) << L'\t'
                        << entry.relative.generic_wstring() << L'\n';
                }
                marker.flush();
                if (!marker) throw std::runtime_error("bundle marker could not be written");
            }
            if (!MoveFileExW(staging.c_str(), cache.c_str(), MOVEFILE_WRITE_THROUGH))
            {
                ThrowLastError("MoveFileExW(runtime cache)");
            }
        }
        catch (...)
        {
            std::filesystem::remove_all(staging, ignored);
            throw;
        }
        if (!CacheReady(cache, key))
        {
            throw std::runtime_error("runtime cache validation failed");
        }
        return ActivateRuntimeCache(root, cache, key);
    }

    bool HasArgument(const wchar_t* expected)
    {
        int count{};
        wchar_t** values = CommandLineToArgvW(GetCommandLineW(), &count);
        if (!values) ThrowLastError("CommandLineToArgvW");
        bool found = false;
        for (int index = 1; index < count; ++index)
        {
            if (std::wstring(values[index]) == expected) found = true;
        }
        LocalFree(values);
        return found;
    }

    void ConfigureRuntimeDirectory(const std::filesystem::path& runtime)
    {
        constexpr wchar_t variable[] =
            L"KOTLETKA_COORDINATOR_RUNTIME_DIRECTORY";
        if (!SetEnvironmentVariableW(variable, runtime.c_str()))
        {
            ThrowLastError("SetEnvironmentVariableW(runtime)");
        }
    }

    std::wstring ExceptionMessage(const std::exception& error)
    {
        const std::string text = error.what();
        if (text.empty()) return L"Unknown error while unpacking the runtime";
        const int required = MultiByteToWideChar(
            CP_UTF8, 0, text.data(), static_cast<int>(text.size()), nullptr, 0);
        if (!required) return L"Error while unpacking the runtime";
        std::wstring wide(static_cast<std::size_t>(required), L'\0');
        MultiByteToWideChar(
            CP_UTF8, 0, text.data(), static_cast<int>(text.size()), wide.data(), required);
        return wide;
    }
}

int WINAPI wWinMain(
    _In_ HINSTANCE instance,
    _In_opt_ HINSTANCE,
    _In_ PWSTR commandLine,
    _In_ int showCommand)
{
    try
    {
        const bool verifyingBundle = HasArgument(VerifyArgument);
        const std::filesystem::path runtime = EnsureRuntime();
        if (verifyingBundle) return 0;
        ConfigureRuntimeDirectory(runtime);
        return KotletkaCoordinatorRun(instance, commandLine, showCommand);
    }
    catch (const std::exception& error)
    {
        const std::wstring message = L"Kotletka Coordinator could not start:\n\n"
            + ExceptionMessage(error);
        MessageBoxW(
            nullptr,
            message.c_str(),
            L"Kotletka Coordinator",
            MB_OK | MB_ICONERROR);
        return 1;
    }
}
