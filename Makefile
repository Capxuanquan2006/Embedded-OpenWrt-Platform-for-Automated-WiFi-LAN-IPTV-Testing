# Host-side collectors (C). Requires: gcc, make, libmosquitto-dev, libxlsxwriter-dev
#   sudo apt-get install -y build-essential libmosquitto-dev libxlsxwriter-dev
CC      ?= gcc
CFLAGS  ?= -std=gnu11 -O2 -Wall -Wextra
LDLIBS  := -lmosquitto -lxlsxwriter

SRC := src/c
BIN := bin
TARGETS := $(BIN)/wifi_ping_test $(BIN)/lan_ping_test $(BIN)/wifi_speedtest $(BIN)/lan_speedtest

all: $(TARGETS)

$(BIN):
	mkdir -p $(BIN)

$(BIN)/wifi_ping_test: $(SRC)/ping_test.c $(SRC)/common.c $(SRC)/common.h | $(BIN)
	$(CC) $(CFLAGS) -o $@ $(SRC)/ping_test.c $(SRC)/common.c $(LDLIBS)

$(BIN)/lan_ping_test: $(SRC)/ping_test.c $(SRC)/common.c $(SRC)/common.h | $(BIN)
	$(CC) $(CFLAGS) -DLAN_MODE -o $@ $(SRC)/ping_test.c $(SRC)/common.c $(LDLIBS)

$(BIN)/wifi_speedtest: $(SRC)/wifi_speedtest.c $(SRC)/common.c $(SRC)/common.h | $(BIN)
	$(CC) $(CFLAGS) -o $@ $(SRC)/wifi_speedtest.c $(SRC)/common.c $(LDLIBS)

$(BIN)/lan_speedtest: $(SRC)/lan_speedtest.c $(SRC)/common.c $(SRC)/common.h | $(BIN)
	$(CC) $(CFLAGS) -o $@ $(SRC)/lan_speedtest.c $(SRC)/common.c $(LDLIBS)

clean:
	rm -f $(TARGETS)

.PHONY: all clean
