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

# The planner: Qwen2.5-Coder-0.5B-Instruct + LoRA (shell-assist-bench), merged, q8_0 GGUF.
MODEL = Asset(
    "planner-v1-q8_0.gguf",
    "https://github.com/BogdanStamenovic/nl2cmd/releases/download/model-v1/planner-v1-q8_0.gguf",
    "6477dccc04284cbcdc5aef8624ac29ee2f38352feb09cda7953d96f6d6b720d6",
    531067872,
)
