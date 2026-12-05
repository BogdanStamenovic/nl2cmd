"""Pinned downloads. Moving a pin is a deliberate code change, never "latest"."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Asset:
    name: str
    url: str
    sha256: str
    size: int
    prompt: int = 1  # model assets: which prompt format it was trained on (prompts.py v1 / v2)


# llama.cpp prebuilt CPU build for x86-64 Linux (glibc). Contains per-microarchitecture
# libggml-cpu-*.so, so one tarball runs on anything from SSE4.2 to Zen 4 / AVX-512.
LLAMA_CPP_TAG = "b12556"
LLAMA_CPP = {
    "x86_64": Asset(
        f"llama-{LLAMA_CPP_TAG}",
        f"https://github.com/ggml-org/llama.cpp/releases/download/{LLAMA_CPP_TAG}/"
        f"llama-{LLAMA_CPP_TAG}-bin-ubuntu-x64.tar.gz",
        "1a573b6089d29c9048eefe8497dd40cac4115400f223d33f2a71e506bf6d5b18",
        23057457,
    ),
}

# The planner. v2 (phase 2 of shell-assist-bench) was trained with the current directory and its
# listing in the prompt (prompts.planner_prompt_v2): 89/125 on the bench test set (same as v1),
# 71/99 on the renamed fixture (v1: 58), 17/30 on requests that don't name their path (v1: 4).
MODEL = Asset(
    "planner-v2-q8_0.gguf",
    "https://github.com/BogdanStamenovic/nl2cmd/releases/download/model-v2/planner-v2-q8_0.gguf",
    "c863f9f94851f678369a2b16ab9a3fae71b775bd9bc3d882d6623404add9253a",
    531067872,
    prompt=2,
)
