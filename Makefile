# LogLens build. GCC by default; `CC=clang make` also works.
ifeq ($(origin CC),default)
CC := gcc
endif
BUILD    ?= build
PYTHON   ?= python3

INCLUDES := -Inative/include -Inative/src
WARN     := -Wall -Wextra -Wpedantic -Wconversion -Wshadow -Wstrict-prototypes -Wmissing-prototypes -Werror
STD      := -std=c11 -D_POSIX_C_SOURCE=200809L
OPT      ?= -O2

LIB_SRC  := $(wildcard native/src/*.c)
TEST_SRC := $(wildcard native/tests/*.c)
CLI_SRC  := native/cli/loglens_cli.c

LIB_CFLAGS  := $(STD) $(WARN) $(OPT) -fPIC -fvisibility=hidden $(INCLUDES) $(CFLAGS)
LIB_LDFLAGS := -shared -Wl,-z,relro,-z,now -Wl,--no-undefined

.PHONY: all lib cli test test-c test-c-asan test-c-valgrind test-py test-py-asan bench clean help print-config

all: lib cli

# Machine-readable build configuration, recorded in every benchmark report.
print-config:
	@echo "cc=$$($(CC) --version | head -n1)"
	@echo "lib_cflags=$(LIB_CFLAGS)"
	@echo "cli_cflags=$(STD) $(WARN) -O2 $(INCLUDES) $(CFLAGS)"

help:
	@echo "targets: lib cli test-c test-c-asan test-c-valgrind test-py test-py-asan test bench clean"

lib: $(BUILD)/libloglens.so
cli: $(BUILD)/loglens

$(BUILD)/libloglens.so: $(LIB_SRC) native/src/ll_internal.h native/include/loglens.h
	@mkdir -p $(BUILD)
	$(CC) $(LIB_CFLAGS) $(LIB_LDFLAGS) -o $@ $(LIB_SRC)

# The CLI links the library sources statically so `loglens` has no runtime dependency on the .so.
$(BUILD)/loglens: $(LIB_SRC) $(CLI_SRC) native/src/ll_internal.h native/include/loglens.h
	@mkdir -p $(BUILD)
	$(CC) $(STD) $(WARN) -O2 $(INCLUDES) $(CFLAGS) -o $@ $(LIB_SRC) $(CLI_SRC)

# ---- C unit tests: library sources are compiled in with -DLL_TESTING (allocation tracking / fault injection)
TEST_CFLAGS := $(STD) $(WARN) -O1 -g -DLL_TESTING $(INCLUDES) -Inative/tests $(CFLAGS)

$(BUILD)/test_c: $(LIB_SRC) $(TEST_SRC) native/tests/ll_test.h native/src/ll_internal.h
	@mkdir -p $(BUILD)
	$(CC) $(TEST_CFLAGS) -o $@ $(LIB_SRC) $(TEST_SRC)

$(BUILD)/test_c_asan: $(LIB_SRC) $(TEST_SRC) native/tests/ll_test.h native/src/ll_internal.h
	@mkdir -p $(BUILD)
	$(CC) $(TEST_CFLAGS) -fsanitize=address,undefined -fno-sanitize-recover=all -fno-omit-frame-pointer \
	    -o $@ $(LIB_SRC) $(TEST_SRC)

test-c: $(BUILD)/test_c
	./$(BUILD)/test_c

test-c-asan: $(BUILD)/test_c_asan
	ASAN_OPTIONS=detect_leaks=1:abort_on_error=0 UBSAN_OPTIONS=print_stacktrace=1 ./$(BUILD)/test_c_asan

test-c-valgrind: $(BUILD)/test_c
	valgrind --error-exitcode=99 --leak-check=full --show-leak-kinds=all --errors-for-leak-kinds=all \
	    ./$(BUILD)/test_c --quick

# ---- Python tests
test-py: lib cli
	$(PYTHON) -m pytest tests -q

# Run the Python tests with the library built under AddressSanitizer (heap overflows / UB inside the .so).
# Python test suite against the ASan/UBSan build of the library. detect_leaks=0: LeakSanitizer reports interpreter
# allocations at exit. quarantine_size_mb=1: ASan's default 256 MB quarantine delays freeing, which made the RSS-growth
# leak test fail with 60-125 MB "growth" (verified: passes with a 1 MB quarantine, so it was the quarantine, not a leak).
test-py-asan: $(BUILD)/asan/libloglens.so cli
	LOGLENS_LIB=$(abspath $(BUILD)/asan/libloglens.so) \
	LD_PRELOAD=$$($(CC) -print-file-name=libasan.so) \
	ASAN_OPTIONS=detect_leaks=0:quarantine_size_mb=1 \
	$(PYTHON) -m pytest tests -q -x

$(BUILD)/asan/libloglens.so: $(LIB_SRC) native/src/ll_internal.h native/include/loglens.h
	@mkdir -p $(BUILD)/asan
	$(CC) $(STD) $(WARN) -O1 -g -fPIC -fvisibility=hidden -fsanitize=address,undefined \
	    -fno-sanitize-recover=all -fno-omit-frame-pointer $(INCLUDES) -shared -o $@ $(LIB_SRC)

test: test-c test-c-asan test-py

# Full benchmark; pass options with e.g. `make bench BENCH_ARGS="--sizes 10000,100000 --repeat 3"`.
bench: lib cli
	PYTHONPATH=python $(PYTHON) -m loglens.bench.harness $(BENCH_ARGS)

clean:
	rm -rf $(BUILD)
