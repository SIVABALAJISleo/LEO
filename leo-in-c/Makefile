CC ?= gcc
UNAME_S := $(shell uname -s 2>/dev/null || echo Windows)
UNAME_M := $(shell uname -m 2>/dev/null || echo x86_64)

CFLAGS = -std=c99 -O3 -s -Wall -Wextra -Werror -ffp-contract=off -fno-associative-math -fopenmp
LDFLAGS = -lm

ifneq ($(filter x86_64 amd64 AMD64,$(UNAME_M)),)
  CFLAGS += -mavx2 -mf16c -mfma
endif

ifeq ($(OS),Windows_NT)
  TARGET = leo.exe
else
  TARGET = leo
  LDFLAGS += -pthread -ldl
endif

all: $(TARGET)

$(TARGET): leo.c
	$(CC) $(CFLAGS) leo.c -o $(TARGET) $(LDFLAGS)

test: $(TARGET)
	python3 verify_parity.py || python verify_parity.py

clean:
	rm -f leo leo.exe verify_results.json
	rm -rf checkpoints __pycache__

.PHONY: all test clean
