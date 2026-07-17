# SPDX-License-Identifier: GPL-2.0-or-later
#
# Makefile for touchscreen-remap (C++ version)
#
# Usage:
#   make              # build
#   make install      # build + install to /usr/local/bin
#   make clean

CXX       ?= g++
CXXFLAGS  ?= -O2 -Wall -Wextra -std=c++17
PREFIX    ?= /usr/local
TARGET     = touchscreen-remap
SRC        = src/touchscreen-remap.cpp

.PHONY: all install uninstall clean

all: $(TARGET)

$(TARGET): $(SRC)
	$(CXX) $(CXXFLAGS) -o $@ $<

install: $(TARGET)
	install -D -m755 $(TARGET) $(DESTDIR)$(PREFIX)/bin/$(TARGET)

uninstall:
	rm -f $(DESTDIR)$(PREFIX)/bin/$(TARGET)

clean:
	rm -f $(TARGET)
