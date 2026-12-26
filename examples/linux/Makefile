# make -C examples/linux [AGENT_DIR=/path/to/portable/agent] [OUT=/tmp/sc]
CC ?= cc
PYTHON ?= python3
AGENT_DIR ?= ../../E18/code/core
OUT ?= build
CPPFLAGS += -I$(AGENT_DIR) -I$(OUT) -DAGENT_ENABLE_TRIGGER=1
CFLAGS ?= -O2 -g
CFLAGS += -std=c11 -Wall -Wextra -Werror
SOURCES = demo.c smartcar_linux.c $(AGENT_DIR)/agent.c
HEADERS = smartcar_linux.h $(addprefix $(AGENT_DIR)/,agent.h agent_config.h agent_codec.h agent_hooks.h)
TARGET = $(OUT)/smartcar-demo

.PHONY: all
all: $(TARGET)

$(OUT)/demo_build.h: $(SOURCES) $(HEADERS) Makefile
	mkdir -p "$(OUT)"
	$(PYTHON) -c 'import hashlib, pathlib, sys; h = hashlib.sha256(); [h.update(hashlib.sha256(pathlib.Path(p).read_bytes()).digest()) for p in sys.argv[1:]]; print("#define DEMO_BUILD_ID {" + ",".join(map(str, h.digest()[:16])) + "}")' $^ > "$@.tmp"
	mv "$@.tmp" "$@"

$(TARGET): $(OUT)/demo_build.h $(SOURCES) $(HEADERS)
	$(CC) $(CPPFLAGS) $(CFLAGS) $(SOURCES) $(LDFLAGS) -o "$@"
