// Copyright (c) 2019-2022 The Bitcoin Core developers
// Distributed under the MIT software license, see the accompanying
// file COPYING or http://www.opensource.org/licenses/mit-license.php.

#include <bitcoin-build-config.h>

#include <clientversion.h>
#include <common/args.h>
#include <flatfile.h>
#include <streams.h>
#include <test/util/setup_common.h>

#include <boost/test/unit_test.hpp>

#if HAVE_FILE_NOCOW && HAVE_BTRFS_STATFS
#if __has_include(<linux/fs.h>)
#include <linux/fs.h>
#endif
#if __has_include(<linux/magic.h>)
#include <linux/magic.h>
#endif
#include <sys/ioctl.h>
#include <sys/types.h>
#if __has_include(<sys/vfs.h>)
#include <sys/vfs.h>
#else
#include <sys/mount.h>
#endif
#endif

BOOST_FIXTURE_TEST_SUITE(flatfile_tests, BasicTestingSetup)

BOOST_AUTO_TEST_CASE(flatfile_filename)
{
    const auto data_dir = m_args.GetDataDirBase();

    FlatFilePos pos(456, 789);

    FlatFileSeq seq1(data_dir, "a", 16 * 1024);
    BOOST_CHECK_EQUAL(seq1.FileName(pos), data_dir / "a00456.dat");

    FlatFileSeq seq2(data_dir / "a", "b", 16 * 1024);
    BOOST_CHECK_EQUAL(seq2.FileName(pos), data_dir / "a" / "b00456.dat");

    // Check default constructor IsNull
    assert(FlatFilePos{}.IsNull());
}

BOOST_AUTO_TEST_CASE(flatfile_open)
{
    const auto data_dir = m_args.GetDataDirBase();
    FlatFileSeq seq(data_dir, "a", 16 * 1024);

    std::string line1("A purely peer-to-peer version of electronic cash would allow online "
                      "payments to be sent directly from one party to another without going "
                      "through a financial institution.");
    std::string line2("Digital signatures provide part of the solution, but the main benefits are "
                      "lost if a trusted third party is still required to prevent double-spending.");

    size_t pos1 = 0;
    size_t pos2 = pos1 + GetSerializeSize(line1);

    // Write first line to file.
    {
        AutoFile file{seq.Open(FlatFilePos(0, pos1))};
        file << LIMITED_STRING(line1, 256);
        BOOST_REQUIRE_EQUAL(file.fclose(), 0);
    }

    // Attempt to append to file opened in read-only mode.
    {
        AutoFile file{seq.Open(FlatFilePos(0, pos2), true)};
        BOOST_CHECK_THROW(file << LIMITED_STRING(line2, 256), std::ios_base::failure);
    }

    // Append second line to file.
    {
        AutoFile file{seq.Open(FlatFilePos(0, pos2))};
        file << LIMITED_STRING(line2, 256);
        BOOST_REQUIRE_EQUAL(file.fclose(), 0);
    }

    // Read text from file in read-only mode.
    {
        std::string text;
        AutoFile file{seq.Open(FlatFilePos(0, pos1), true)};

        file >> LIMITED_STRING(text, 256);
        BOOST_CHECK_EQUAL(text, line1);

        file >> LIMITED_STRING(text, 256);
        BOOST_CHECK_EQUAL(text, line2);
    }

    // Read text from file with position offset.
    {
        std::string text;
        AutoFile file{seq.Open(FlatFilePos(0, pos2))};

        file >> LIMITED_STRING(text, 256);
        BOOST_CHECK_EQUAL(text, line2);
        BOOST_REQUIRE_EQUAL(file.fclose(), 0);
    }

    // Ensure another file in the sequence has no data.
    {
        std::string text;
        AutoFile file{seq.Open(FlatFilePos(1, pos2))};
        BOOST_CHECK_THROW(file >> LIMITED_STRING(text, 256), std::ios_base::failure);
        BOOST_REQUIRE_EQUAL(file.fclose(), 0);
    }
}

BOOST_AUTO_TEST_CASE(flatfile_allocate)
{
    const auto data_dir = m_args.GetDataDirBase();
    FlatFileSeq seq(data_dir, "a", 100);

    bool out_of_space;

    BOOST_CHECK_EQUAL(seq.Allocate(FlatFilePos(0, 0), 1, out_of_space), 100U);
    BOOST_CHECK_EQUAL(fs::file_size(seq.FileName(FlatFilePos(0, 0))), 100U);
    BOOST_CHECK(!out_of_space);

    BOOST_CHECK_EQUAL(seq.Allocate(FlatFilePos(0, 99), 1, out_of_space), 0U);
    BOOST_CHECK_EQUAL(fs::file_size(seq.FileName(FlatFilePos(0, 99))), 100U);
    BOOST_CHECK(!out_of_space);

    BOOST_CHECK_EQUAL(seq.Allocate(FlatFilePos(0, 99), 2, out_of_space), 101U);
    BOOST_CHECK_EQUAL(fs::file_size(seq.FileName(FlatFilePos(0, 99))), 200U);
    BOOST_CHECK(!out_of_space);
}

#if HAVE_FILE_NOCOW && HAVE_BTRFS_STATFS
BOOST_AUTO_TEST_CASE(flatfile_nocow)
{
    const auto dir = m_args.GetDataDirBase() / "nocow";
    fs::create_directories(dir);

    struct statfs filesystem{};
    BOOST_REQUIRE_EQUAL(statfs(dir.c_str(), &filesystem), 0);
    const bool btrfs{static_cast<unsigned long>(filesystem.f_type) == BTRFS_SUPER_MAGIC};

    FILE* probe{fsbridge::fopen(dir, "rb")};
    BOOST_REQUIRE(probe);
    int dir_flags{};
    const int probe_result{ioctl(fileno(probe), FS_IOC_GETFLAGS, &dir_flags)};
    BOOST_REQUIRE_EQUAL(std::fclose(probe), 0);
    if (probe_result != 0 && !btrfs) {
        BOOST_TEST_MESSAGE("Filesystem does not support reading file attributes; skipping NOCOW checks");
        return;
    }
    BOOST_REQUIRE_EQUAL(probe_result, 0);

    const auto get_flags = [](const fs::path& path) {
        FILE* file{fsbridge::fopen(path, "rb")};
        BOOST_REQUIRE(file);
        int flags{};
        const int result{ioctl(fileno(file), FS_IOC_GETFLAGS, &flags)};
        BOOST_REQUIRE_EQUAL(std::fclose(file), 0);
        BOOST_REQUIRE_EQUAL(result, 0);
        return flags;
    };
    const auto set_flags = [](const fs::path& path, int flags) {
        FILE* file{fsbridge::fopen(path, "rb")};
        BOOST_REQUIRE(file);
        const int result{ioctl(fileno(file), FS_IOC_SETFLAGS, &flags)};
        BOOST_REQUIRE_EQUAL(std::fclose(file), 0);
        BOOST_REQUIRE_EQUAL(result, 0);
    };
    if (btrfs && (dir_flags & (FS_NOCOW_FL | FS_COMPR_FL))) set_flags(dir, dir_flags & ~(FS_NOCOW_FL | FS_COMPR_FL));

    FlatFileSeq generic{dir, "test", 4096};
    FlatFileSeq automatic{dir, "test", 4096, NoCowMode::Auto};
    FlatFileSeq disabled{dir, "test", 4096, NoCowMode::Disabled};
    FlatFileSeq enabled{dir, "test", 4096, NoCowMode::Forced};
    const auto open_file = [](const FlatFileSeq& seq, const FlatFilePos& pos, bool read_only = false) {
        AutoFile file{seq.Open(pos, read_only)};
        BOOST_REQUIRE(!file.IsNull());
    };
    const auto flags_at = [&](const FlatFilePos& pos) { return get_flags(generic.FileName(pos)); };
    const auto nocow_at = [&](const FlatFilePos& pos) { return (flags_at(pos) & FS_NOCOW_FL) != 0; };

    open_file(generic, {0, 0});
    const bool inherited{nocow_at({0, 0})};
    if (btrfs) BOOST_CHECK(!inherited);

    open_file(automatic, {1, 0});
    BOOST_CHECK_EQUAL(nocow_at({1, 0}), btrfs || inherited);
    open_file(disabled, {2, 0});
    BOOST_CHECK_EQUAL(nocow_at({2, 0}), inherited);
    open_file(enabled, {3, 0});
    if (btrfs) BOOST_CHECK(nocow_at({3, 0}));

    open_file(generic, {4, 0});
    open_file(automatic, {4, 0});
    BOOST_CHECK_EQUAL(nocow_at({4, 0}), btrfs || inherited);
    open_file(generic, {5, 0});
    open_file(automatic, {5, 128});
    BOOST_CHECK_EQUAL(nocow_at({5, 0}), btrfs || inherited);
    open_file(automatic, {6, 128});
    BOOST_CHECK_EQUAL(nocow_at({6, 0}), btrfs || inherited);

    bool out_of_space{false};
    BOOST_REQUIRE_EQUAL(automatic.Allocate({7, 0}, 1, out_of_space), 4096U);
    BOOST_CHECK(!out_of_space);
    BOOST_CHECK_EQUAL(fs::file_size(generic.FileName({7, 0})), 4096U);
    BOOST_CHECK_EQUAL(nocow_at({7, 0}), btrfs || inherited);

    {
        FILE* file{generic.Open({8, 0})};
        BOOST_REQUIRE(file);
        BOOST_REQUIRE_EQUAL(std::fputc('x', file), 'x');
        BOOST_REQUIRE_EQUAL(std::fclose(file), 0);
    }
    const int nonempty_flags{flags_at({8, 0})};
    open_file(enabled, {8, 0});
    open_file(enabled, {8, 1});
    BOOST_CHECK_EQUAL(flags_at({8, 0}), nonempty_flags);

    open_file(generic, {9, 0});
    const int readonly_flags{flags_at({9, 0})};
    open_file(automatic, {9, 0}, true);
    BOOST_CHECK_EQUAL(flags_at({9, 0}), readonly_flags);

    if (btrfs) {
        const auto inherited_dir = dir / "inherited";
        fs::create_directories(inherited_dir);
        set_flags(inherited_dir, get_flags(inherited_dir) | FS_NOCOW_FL);
        FlatFileSeq inherited_disabled{inherited_dir, "test", 4096, NoCowMode::Disabled};
        open_file(inherited_disabled, {0, 0});
        BOOST_CHECK(get_flags(inherited_disabled.FileName({0, 0})) & FS_NOCOW_FL);
        open_file(inherited_disabled, {0, 0});
        BOOST_CHECK(get_flags(inherited_disabled.FileName({0, 0})) & FS_NOCOW_FL);

        const auto compressed_dir = dir / "compressed";
        fs::create_directories(compressed_dir);
        set_flags(compressed_dir, get_flags(compressed_dir) | FS_COMPR_FL);
        FlatFileSeq compressed_auto{compressed_dir, "test", 4096, NoCowMode::Auto};
        FlatFileSeq compressed_disabled{compressed_dir, "test", 4096, NoCowMode::Disabled};
        FlatFileSeq compressed_enabled{compressed_dir, "test", 4096, NoCowMode::Forced};

        bool preserves_compression{false};
        {
            FILE* probe_file{compressed_disabled.Open({5, 0})};
            AutoFile probe{probe_file};
            BOOST_REQUIRE(!probe.IsNull());
            int combined_flags{get_flags(compressed_disabled.FileName({5, 0})) | FS_NOCOW_FL};
            if (ioctl(fileno(probe_file), FS_IOC_SETFLAGS, &combined_flags) == 0) {
                combined_flags = get_flags(compressed_disabled.FileName({5, 0}));
                preserves_compression = (combined_flags & FS_NOCOW_FL) && (combined_flags & FS_COMPR_FL);
            } else {
                BOOST_REQUIRE(errno == EINVAL || errno == EOPNOTSUPP);
            }
        }
        open_file(compressed_auto, {0, 0});
        int flags{get_flags(compressed_auto.FileName({0, 0}))};
        BOOST_CHECK(flags & FS_COMPR_FL);
        BOOST_CHECK_EQUAL(bool(flags & FS_NOCOW_FL), preserves_compression);
        open_file(compressed_disabled, {1, 0});
        flags = get_flags(compressed_disabled.FileName({1, 0}));
        BOOST_CHECK(flags & FS_COMPR_FL);
        BOOST_CHECK(!(flags & FS_NOCOW_FL));
        open_file(compressed_enabled, {2, 0});
        flags = get_flags(compressed_enabled.FileName({2, 0}));
        BOOST_CHECK_EQUAL(bool(flags & FS_COMPR_FL), preserves_compression);
        BOOST_CHECK(flags & FS_NOCOW_FL);
        BOOST_CHECK(get_flags(compressed_dir) & FS_COMPR_FL);

        {
            FILE* file{compressed_auto.Open({3, 0})};
            BOOST_REQUIRE(file);
            BOOST_REQUIRE_EQUAL(std::fputc('x', file), 'x');
            BOOST_REQUIRE_EQUAL(std::fclose(file), 0);
        }
        const int compressed_nonempty_flags{get_flags(compressed_auto.FileName({3, 0}))};
        BOOST_CHECK(compressed_nonempty_flags & FS_COMPR_FL);
        BOOST_CHECK(!(compressed_nonempty_flags & FS_NOCOW_FL));
        open_file(compressed_enabled, {3, 0});
        BOOST_CHECK_EQUAL(get_flags(compressed_enabled.FileName({3, 0})), compressed_nonempty_flags);
        BOOST_REQUIRE_EQUAL(compressed_enabled.Allocate({4, 0}, 1, out_of_space), 4096U);
        flags = get_flags(compressed_enabled.FileName({4, 0}));
        BOOST_CHECK_EQUAL(bool(flags & FS_COMPR_FL), preserves_compression);
        BOOST_CHECK(flags & FS_NOCOW_FL);
    }
}
#endif

BOOST_AUTO_TEST_CASE(flatfile_flush)
{
    const auto data_dir = m_args.GetDataDirBase();
    FlatFileSeq seq(data_dir, "a", 100);

    bool out_of_space;
    seq.Allocate(FlatFilePos(0, 0), 1, out_of_space);

    // Flush without finalize should not truncate file.
    seq.Flush(FlatFilePos(0, 1));
    BOOST_CHECK_EQUAL(fs::file_size(seq.FileName(FlatFilePos(0, 1))), 100U);

    // Flush with finalize should truncate file.
    seq.Flush(FlatFilePos(0, 1), true);
    BOOST_CHECK_EQUAL(fs::file_size(seq.FileName(FlatFilePos(0, 1))), 1U);
}

BOOST_AUTO_TEST_SUITE_END()
