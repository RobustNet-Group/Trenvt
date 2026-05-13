# CUDA dev image (includes compilers + headers). If you don’t need GPU, switch to e.g. ubuntu:24.04.
FROM nvcr.io/nvidia/cuda:12.8.0-cudnn-devel-ubuntu24.04

SHELL ["/bin/bash", "-lc"]
ENV DEBIAN_FRONTEND=noninteractive

# Create a non-root user so the container behaves more like a real dev machine.
# UID=1000 matches the common host user id (helps avoid permission pain on bind mounts).
ARG USER=ubuntu
ARG UID=1000
# RUN useradd -m -u "${UID}" -s /bin/bash "${USER}"

# Minimal set of tools I tend to want in a sandbox: build tooling, git, tmux, etc.
RUN apt-get update && \
    apt-get install -y --no-install-recommends \
      build-essential \
      curl \
      git \
      nano \
      ninja-build \
      numactl \
      tmux && \
    rm -rf /var/lib/apt/lists/*

USER ubuntu
# Put the venv in $HOME and ensure both venv + uv are on PATH for interactive shells.
ENV VIRTUAL_ENV="/home/ubuntu/.venv" \
  PATH="/home/ubuntu/.venv/bin:/home/ubuntu/.local/bin:${PATH}" \
  TERM=xterm-256color \
  COLORTERM=truecolor \
  LANG=en_US.UTF-8

# Install uv (fast Python package manager) and Claude Code CLI.
RUN curl -LsSf https://astral.sh/uv/install.sh | sh && \
    curl -fsSL https://claude.ai/install.sh | bash

# Example Python env. Keep/remove depending on whether you need PyTorch in this sandbox.
RUN uv venv "${VIRTUAL_ENV}" --python 3.12 && \
    uv pip install cmake && \
    uv pip install torch==2.9.0 torchvision==0.24.0 torchaudio==2.9.0 \
      --index-url https://download.pytorch.org/whl/cu128

# Optional: a nicer tmux UX for long agent runs.
COPY --chown=ubuntu:ubuntu .tmux.conf /home/ubuntu/.tmux.conf

WORKDIR /workspace
CMD ["/bin/bash"]

