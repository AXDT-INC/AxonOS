# syntax=docker/dockerfile:1
ARG AXONOS_GATE_BASE=nvidia/cuda:12.2.2-cudnn8-devel-ubuntu22.04
FROM node:22-alpine@sha256:c610fcdfb1d5b4740dd70c284ed3cb16bb857e0f7166196e36a5501df7a3aa32 AS account-ui
WORKDIR /account
COPY novnc-theme/account/package*.json ./
RUN npm ci --ignore-scripts --no-audit --no-fund
COPY novnc-theme/account/sign-in.js ./
RUN npm run build

FROM ${AXONOS_GATE_BASE}

ENV DEBIAN_FRONTEND=noninteractive
ENV USER=aXonian

# Basic system setup. xfce4 pulls in xfce4-screensaver as a recommended
# package. AxonOS sessions are already wallet-gated, and the locker can be
# D-Bus activated even after its idle settings are disabled and its process is
# killed. Purge it after package installation so stale per-wallet XFCE state or
# a lock shortcut can never strand a remote user at a PAM password prompt.
RUN apt update && apt install -y \
    xfce4 xfce4-goodies tightvncserver \
    novnc websockify python3 python-is-python3 python3-pip python3-websockify \
    xterm curl sudo git wget supervisor \
    dbus-x11 gvfs policykit-1 thunar \
    software-properties-common gnupg2 \
    zstd \
    bzip2 \
    libgl1-mesa-glx libglib2.0-0 \
    libsm6 libxrender1 libxext6 \
    libglvnd0 \
    libgl1 \
    libglx0 \
    libegl1 \
    mesa-utils \
    ocl-icd-libopencl1 \
    opencl-headers \
    clinfo lshw \
    freeglut3-dev \
    python3-gi \
    gir1.2-gtk-3.0 \
    gir1.2-notify-0.7 \
    x11vnc \
    xvfb \
    gir1.2-webkit2-4.0 \
    cmake \
    pkg-config \
    build-essential \
    libgtk-3-dev \
    libwebkit2gtk-4.0-dev \
    libnotify-dev \
    libglib2.0-dev \
    libgtk-3-dev \
    fonts-noto-color-emoji \
    fonts-symbola \
    adwaita-icon-theme \
    hicolor-icon-theme \
    gnome-icon-theme \
    gnome-icon-theme-symbolic \
    libgtk-3-bin \
    xdotool \
    xclip \
    x11-xserver-utils \
    xautomation \
    scrot \
    imagemagick \
    gnome-screenshot \
    x11-apps \
    && apt-get purge -y xfce4-screensaver \
    && apt clean

# Warm icon caches for desktop icons
RUN gtk-update-icon-cache -f /usr/share/icons/Adwaita || true && \
    gtk-update-icon-cache -f /usr/share/icons/hicolor || true && \
    gtk-update-icon-cache -f /usr/share/icons/gnome || true

# Install Firefox ESR (non-snap) for Ubuntu base image
RUN apt update && apt install -y ca-certificates gnupg && \
    install -d -m 0755 /etc/apt/keyrings && \
    curl -fsSL https://packages.mozilla.org/apt/repo-signing-key.gpg \
      | gpg --dearmor -o /etc/apt/keyrings/mozilla.gpg && \
    echo "deb [signed-by=/etc/apt/keyrings/mozilla.gpg] https://packages.mozilla.org/apt mozilla main" \
      > /etc/apt/sources.list.d/mozilla.list && \
    apt update && apt install -y firefox-esr && \
    apt clean && rm -rf /var/lib/apt/lists/*

# Set up OS identification
RUN echo 'NAME="AxonOS"\n\
VERSION="0.1"\n\
ID=axonos\n\
ID_LIKE=ubuntu\n\
PRETTY_NAME="AxonOS"\n\
VERSION_ID="0.1"\n\
SUPPORT_URL="https://github.com/AxonDAO-AXGT/AxonOS/issues"\n\
BUG_REPORT_URL="https://github.com/AxonDAO-AXGT/AxonOS/issues"' > /etc/os-release && \
    echo 'AxonOS' > /etc/hostname && \
    mv /bin/uname /bin/uname.real && \
    echo '#!/bin/sh\nif [ "$1" = "-a" ]; then\n  echo -n "AxonOS " && /bin/uname.real -a\nelse\n  /bin/uname.real "$@"\nfi' > /bin/uname && \
    chmod +x /bin/uname

# AXONOS_SKIP_HEAVY=1 builds a minimal variant for hosted CI, whose build
# backend has under 50 GB of disk in total: every science application, the
# Ollama runtime and model, MPI, the NVIDIA HPC SDK and GROMACS are skipped.
# What remains is the platform core: CUDA base, desktop stack, NVIDIA Xorg
# userspace, JupyterLab, OpenCode, Syncthing, the gate and its agents. Each
# skipped step is marked "SKIPPED when AXONOS_SKIP_HEAVY=1" with its runtime
# effect. The default keeps the full image; do not change it for production.
ARG AXONOS_SKIP_HEAVY=0

# Install Ollama and pull qwen3.8:latest (optional install-script SHA256 verification).
# Provide OLLAMA_INSTALL_SHA256 to verify the downloaded script before execution.
# SKIPPED when AXONOS_SKIP_HEAVY=1: only the `ollama pull` (~17 GB model layer).
# Ollama itself is still installed and supervised; the slim image starts with
# an empty model store, so the first `ollama run qwen3.8` in a session downloads
# the model at that point instead of finding it baked in.
ARG OLLAMA_INSTALL_SHA256=""
# SKIPPED when AXONOS_SKIP_HEAVY=1: the whole Ollama step (~2 GB runtime + ~17 GB model); the ollama supervisor program then exits FATAL and the assistant has no local model.
RUN if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: skipping Ollama runtime and model"; exit 0; fi && \
    curl --proto '=https' --tlsv1.2 -fsSL https://ollama.com/install.sh \
      -o /tmp/ollama_install.sh && \
    if [ -n "$OLLAMA_INSTALL_SHA256" ]; then \
      echo "$OLLAMA_INSTALL_SHA256  /tmp/ollama_install.sh" | sha256sum -c -; \
    fi && \
    sh /tmp/ollama_install.sh && \
    rm -f /tmp/ollama_install.sh && \
    if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: not baking qwen3.8 into the image"; exit 0; fi && \
    (ollama serve >/tmp/ollama-build.log 2>&1 & \
     OLLAMA_PID=$!; \
     sleep 5; \
     ollama pull qwen3.8:latest; \
     PULL_STATUS=$?; \
     kill "$OLLAMA_PID" 2>/dev/null || true; \
     wait "$OLLAMA_PID" 2>/dev/null || true; \
     exit "$PULL_STATUS")

# Create user and set password. The password still backs the account/VNC
# login, but sudo is passwordless: sessions are single-tenant containers whose
# only user is $USER, and a password prompt on every sudo in
# desktop terminals and direct-SSH sessions is pure friction. /etc/sudoers.d is
# image-level (not masked by the per-wallet home volume) so it applies to every
# session, and visudo -c fails the build if the drop-in is ever malformed.
ARG AXONOS_CREDENTIAL_CACHE_NONCE
RUN --mount=type=secret,id=axonos_password,required=true \
    test -n "${AXONOS_CREDENTIAL_CACHE_NONCE:?fresh build nonce required}" && \
    test -s /run/secrets/axonos_password && \
    useradd -ms /bin/bash $USER && \
    { printf '%s:' "$USER"; cat /run/secrets/axonos_password; printf '\n'; } | chpasswd && adduser $USER sudo && \
    printf '%s\n' "$USER ALL=(ALL:ALL) NOPASSWD: ALL" "Defaults:$USER !lecture" \
      > /etc/sudoers.d/90-axonos-$USER && \
    chmod 0440 /etc/sudoers.d/90-axonos-$USER && \
    visudo -cf /etc/sudoers.d/90-axonos-$USER

# Configure bash prompt and hostname for the user
RUN echo 'export PS1="\[\033[01;32m\]$USER@AxonOS\[\033[00m\]:\[\033[01;34m\]\w\[\033[00m\]\$ "\n\
# Set hostname in current shell\n\
if [ -z "$HOSTNAME" ] || [[ "$HOSTNAME" =~ ^[0-9a-f]{12}$ ]]; then\n\
    export HOSTNAME=AxonOS\n\
fi' >> /home/$USER/.bashrc && \
    chown $USER:$USER /home/$USER/.bashrc

# OpenCode CLI: pin the server API version used by the GTK integration.
ARG OPENCODE_VERSION="1.18.26"
RUN su - $USER -c "curl -fsSL https://opencode.ai/install | bash -s -- --version ${OPENCODE_VERSION}" && \
    install -D -o root -g root -m 0755 /home/$USER/.opencode/bin/opencode /usr/local/libexec/opencode && \
    ln -sf /usr/local/libexec/opencode /usr/local/bin/opencode

# Install JupyterLab and other global Python tools with default pip
RUN pip install --no-cache-dir jupyterlab


# Install R for Ubuntu 22.04 (jammy)
# SKIPPED when AXONOS_SKIP_HEAVY=1: R (r-base) and its apt repo.
RUN if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: skipping R"; exit 0; fi && \
    apt update -qq && \
    apt install --no-install-recommends -y ca-certificates curl gnupg && \
    install -d -m 0755 /etc/apt/keyrings && \
    curl -fsSL https://cloud.r-project.org/bin/linux/ubuntu/marutter_pubkey.asc \
      | gpg --dearmor -o /etc/apt/keyrings/cran.gpg && \
    echo "deb [signed-by=/etc/apt/keyrings/cran.gpg] https://cloud.r-project.org/bin/linux/ubuntu jammy-cran40/" \
      > /etc/apt/sources.list.d/cran.list && \
    apt update -qq && \
    apt install --no-install-recommends -y r-base

# Install RStudio Desktop (Open Source)
# SKIPPED when AXONOS_SKIP_HEAVY=1: RStudio Desktop (~1.6 GB).
RUN if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: skipping RStudio Desktop"; exit 0; fi && \
    apt update && apt install -y gdebi-core && \
    wget https://download1.rstudio.org/electron/jammy/amd64/rstudio-2025.05.0-496-amd64.deb && \
    gdebi -n rstudio-2025.05.0-496-amd64.deb && \
    rm rstudio-2025.05.0-496-amd64.deb && \
    echo '[Desktop Entry]\nName=RStudio\nExec=rstudio --no-sandbox\nIcon=rstudio\nType=Application\nCategories=Development;' \
    > /usr/share/applications/rstudio.desktop

# Install Spyder (Scientific Python IDE)
# Ubuntu apt matplotlib is built against NumPy 1.x; pip NumPy 2.x breaks Spyder kernels (_ARRAY_API).
# Keep the tested roots and Pylint intersection fixed with Ubuntu's existing pip.
# Bound resolution so a future dependency conflict cannot consume hours silently.
# SKIPPED when AXONOS_SKIP_HEAVY=1: Spyder, matplotlib and the pinned NumPy (~0.8 GB).
COPY docker/scientific-python.txt /opt/axonos-build/scientific-python.txt
RUN if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: skipping Spyder"; exit 0; fi && \
    timeout --kill-after=30s 30m /usr/bin/python3 -m pip install --no-cache-dir \
        -r /opt/axonos-build/scientific-python.txt

# Install UGENE (Bioinformatics suite)
# SKIPPED when AXONOS_SKIP_HEAVY=1: UGENE (~1.5 GB); the ugenecl symlink step below is already conditional.
RUN if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: skipping UGENE"; exit 0; fi && \
    wget https://github.com/ugeneunipro/ugene/releases/download/52.1/ugene-52.1-linux-x86-64.tar.gz && \
    tar -xzf ugene-52.1-linux-x86-64.tar.gz -C /opt && \
    rm ugene-52.1-linux-x86-64.tar.gz && \
    ln -s /opt/ugene-52.1/ugene /usr/local/bin/ugene && \
    echo '[Desktop Entry]\nName=UGENE\nExec=ugene -ui\nIcon=/opt/ugene-52.1/ugene.png\nType=Application\nCategories=Science;' \
    > /usr/share/applications/ugene.desktop

# Install GNU Octave (Matlab-like)
# SKIPPED when AXONOS_SKIP_HEAVY=1: GNU Octave (~0.5 GB).
RUN if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: skipping GNU Octave"; exit 0; fi && \
    apt update && apt install -y octave

# Install Fiji (ImageJ) with bundled JDK
# SKIPPED when AXONOS_SKIP_HEAVY=1: Fiji/ImageJ (~0.8 GB).
RUN if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: skipping Fiji"; exit 0; fi && \
    apt update && apt install -y unzip && \
    wget https://mirrors.pasteur.fr/fiji/downloads/stable/fiji-stable-linux64-jdk.zip && \
    unzip fiji-stable-linux64-jdk.zip -d /opt && \
    rm fiji-stable-linux64-jdk.zip && \
    chown $USER:$USER -R /opt/Fiji.app && \
    chmod +x /opt/Fiji.app/fiji-linux-x64 && \
    ln -s /opt/Fiji.app /opt/Fiji && \
    echo 'alias fiji=/opt/Fiji.app/fiji-linux-x64' >> /home/$USER/.bashrc && \
    echo '[Desktop Entry]\nName=Fiji\nExec=bash -c "cd /opt/Fiji.app && ./fiji"\nIcon=applications-science\nType=Application\nCategories=Science;' \
    > /usr/share/applications/fiji.desktop

# Install Nextflow
# SKIPPED when AXONOS_SKIP_HEAVY=1: Nextflow and its JRE (~0.25 GB).
RUN if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: skipping Nextflow"; exit 0; fi && \
    apt-get update && apt-get install -y openjdk-17-jre-headless && \
    apt-get clean && rm -rf /var/lib/apt/lists/* && \
    curl -s https://get.nextflow.io | bash && \
    mv /nextflow /usr/bin/nextflow && \
    chmod +x /usr/bin/nextflow && \
    chown $USER:$USER /usr/bin/nextflow

# Install QGIS and GRASS GIS 8
# SKIPPED when AXONOS_SKIP_HEAVY=1: QGIS and GRASS (~1.5 GB).
RUN if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: skipping QGIS"; exit 0; fi && \
    apt update && apt install -y qgis qgis-plugin-grass grass && \
    if [ -f /usr/share/applications/grass.desktop ]; then \
      sed -i 's|^Exec=grass$|Exec=bash -c "export GRASS_PYTHON=/usr/bin/python3; grass"|' /usr/share/applications/grass.desktop; \
    elif [ -f /usr/share/applications/grass82.desktop ]; then \
      sed -i 's|^Exec=grass$|Exec=bash -c "export GRASS_PYTHON=/usr/bin/python3; grass"|' /usr/share/applications/grass82.desktop; \
    fi && \
    echo 'export GRASS_PYTHON=/usr/bin/python3' >> /home/$USER/.bashrc && \
    echo 'export GRASS_PYTHON=/usr/bin/python3' >> /root/.bashrc && \
    update-desktop-database /usr/share/applications

# Install IPFS CLI
# SKIPPED when AXONOS_SKIP_HEAVY=1: the IPFS CLI (kubo); the ipfs supervisor program and startup.sh init then log failures and continue.
RUN if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: skipping IPFS CLI"; exit 0; fi && \
    curl --proto '=https' --proto-redir '=https' --tlsv1.2 --fail --location --show-error --silent \
        --connect-timeout 20 --max-time 600 --retry 0 \
        https://github.com/ipfs/kubo/releases/download/v0.24.0/kubo_v0.24.0_linux-amd64.tar.gz \
        -o kubo_v0.24.0_linux-amd64.tar.gz && \
    printf '%s  %s\n' '80aadb72fa23b216310dc0c9f307ba383ab90fbb43043ab321d9f0f8edc74b8c28bb9c2ef73b702814aba379bd15b786d9ca4330474a3f807a83211db3f0e279' \
        'kubo_v0.24.0_linux-amd64.tar.gz' | sha512sum -c - && \
    tar -xzf kubo_v0.24.0_linux-amd64.tar.gz && \
    cd kubo && \
    bash install.sh && \
    cd .. && \
    rm -rf kubo kubo_v0.24.0_linux-amd64.tar.gz

# Install IPFS Desktop (GUI)
# SKIPPED when AXONOS_SKIP_HEAVY=1: IPFS Desktop (~0.35 GB).
RUN if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: skipping IPFS Desktop"; exit 0; fi && \
    wget https://github.com/ipfs/ipfs-desktop/releases/download/v0.30.2/ipfs-desktop-0.30.2-linux-amd64.deb && \
    apt install -y ./ipfs-desktop-0.30.2-linux-amd64.deb && \
    rm ipfs-desktop-0.30.2-linux-amd64.deb

# Configure IPFS for automatic startup
RUN mkdir -p /home/$USER/.ipfs && \
    chown -R $USER:$USER /home/$USER/.ipfs && \
    echo 'export IPFS_PATH=/home/aXonian/.ipfs' >> /home/$USER/.bashrc && \
    echo 'export IPFS_PATH=/home/aXonian/.ipfs' >> /root/.bashrc

# Copy IPFS status checker script
COPY check_ipfs.sh /usr/local/bin/check_ipfs.sh
RUN chmod +x /usr/local/bin/check_ipfs.sh

# Add IPFS status checker desktop entry
COPY ipfs-status.desktop /usr/share/applications/ipfs-status.desktop

# Syncthing (GUI)
RUN apt update && apt install -y syncthing


# EtherCalc (via Browser)
RUN echo '[Desktop Entry]\nName=EtherCalc\nExec=firefox https://calc.domainepublic.net\nIcon=applications-office\nType=Application\nCategories=Office;' \
    > /usr/share/applications/ethercalc.desktop
# BeakerX for JupyterLab (multi-language kernel extension)
# SKIPPED when AXONOS_SKIP_HEAVY=1: BeakerX kernels (~0.65 GB).
RUN if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: skipping BeakerX"; exit 0; fi && \
    pip install --no-cache-dir beakerx && \
    beakerx install
    
# NGL Viewer (via Browser)
RUN echo '[Desktop Entry]\nName=NGL Viewer\nExec=firefox https://nglviewer.org/ngl\nIcon=applications-science\nType=Application\nCategories=Science;' \
    > /usr/share/applications/nglviewer.desktop

# Remix IDE (via Browser)
RUN echo '[Desktop Entry]\nName=Remix IDE\nExec=firefox https://remix.ethereum.org\nIcon=applications-development\nType=Application\nCategories=Development;' \
    > /usr/share/applications/remix-ide.desktop

# Nault (Nano wallet via Browser)
RUN echo '[Desktop Entry]\nName=Nault\nExec=firefox https://nault.cc\nIcon=applications-finance\nType=Application\nCategories=Finance;' \
    > /usr/share/applications/nault.desktop

# Clone and install CellModeller
WORKDIR /opt
# SKIPPED when AXONOS_SKIP_HEAVY=1: the CellModeller checkout and its deps; /usr/local/bin/cellmodeller-gui is still installed but has nothing to launch.
RUN if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: skipping CellModeller"; exit 0; fi && \
    git clone https://github.com/cellmodeller/CellModeller.git && \
    cd /opt/CellModeller && pip install -e . && \
    mkdir /opt/data && \
    chown -R $USER:$USER /opt/data && \
    echo '[Desktop Entry]\nName=CellModeller\nExec=terminator --title "CellModeller — Simulation Output" -x /usr/local/bin/cellmodeller-gui --hold\nIcon=applications-science\nType=Application\nTerminal=false\nCategories=Science;' \
    > /usr/share/applications/cellmodeller.desktop && \
    chmod 644 /usr/share/applications/cellmodeller.desktop && \
    update-desktop-database /usr/share/applications

# Install newer CMake (GROMACS 2026 requires >= 3.28)
RUN apt-get remove -y cmake && \
    apt-get autoremove -y && \
    wget -O /tmp/cmake.sh https://github.com/Kitware/CMake/releases/download/v4.2.3/cmake-4.2.3-linux-x86_64.sh && \
    chmod +x /tmp/cmake.sh && \
    /tmp/cmake.sh --skip-license --prefix=/usr/local && \
    rm -f /tmp/cmake.sh

ARG GMX_CUDA_ARCHS="70;75;86;89"

# Install CUDA-aware UCX + OpenMPI
# SKIPPED when AXONOS_SKIP_HEAVY=1: the CUDA-aware UCX + OpenMPI build and its deps (/opt/ucx, /opt/openmpi); the ENV/profile.d entries below then point at empty paths.
RUN if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: skipping UCX and OpenMPI"; exit 0; fi && \
    apt update && apt install -y \
    autoconf \
    automake \
    libevent-dev \
    libhwloc-dev \
    libibverbs-dev \
    libnuma-dev \
    libpciaccess-dev \
    librdmacm-dev \
    libtool \
    libtool-bin \
    m4 \
    flex \
    bison \
    perl \
    file \
    && apt clean && \
    git clone --depth 1 https://github.com/openucx/ucx.git /opt/ucx-src && \
    cd /opt/ucx-src && \
    ./autogen.sh && \
    ./configure --prefix=/opt/ucx --enable-mt --enable-cuda --with-cuda=/usr/local/cuda && \
    make -j"$(nproc)" && \
    make install && \
    git init /opt/ompi-src && \
    cd /opt/ompi-src && \
    git remote add origin https://github.com/open-mpi/ompi.git && \
    git fetch --depth 1 origin fc067265a0c66d9ea71837c5ea9ffc37a0435079 && \
    git checkout FETCH_HEAD && \
    git submodule update --init --recursive --depth 1 && \
    ./autogen.pl && \
    ./configure --prefix=/opt/openmpi --with-ucx=/opt/ucx --with-cuda=/usr/local/cuda --enable-mpirun-prefix-by-default && \
    make -j"$(nproc)" && \
    make install && \
    rm -rf /opt/ucx-src /opt/ompi-src

# Install NVIDIA HPC SDK (cuFFTMp + NVSHMEM) — repo + small deps first
# SKIPPED when AXONOS_SKIP_HEAVY=1: the HPC SDK apt repo and gfortran.
RUN if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: skipping NVHPC repo and gfortran"; exit 0; fi && \
    curl -fsSL https://developer.download.nvidia.com/hpc-sdk/ubuntu/DEB-GPG-KEY-NVIDIA-HPC-SDK | \
    gpg --dearmor -o /usr/share/keyrings/nvidia-hpcsdk-archive-keyring.gpg && \
    echo "deb [signed-by=/usr/share/keyrings/nvidia-hpcsdk-archive-keyring.gpg] https://developer.download.nvidia.com/hpc-sdk/ubuntu/amd64 /" \
    > /etc/apt/sources.list.d/nvhpc.list && \
    apt update -y && \
    apt install -y --no-install-recommends gfortran gfortran-11 libgfortran-11-dev && \
    apt clean && rm -rf /var/lib/apt/lists/*

# Install NVHPC 26.1 + CUDA multi package (includes cuFFTMp)
# SKIPPED when AXONOS_SKIP_HEAVY=1: the whole ~33 GB SDK is left out, so the slim
# image has no cuFFTMp and no NVSHMEM under /opt/nvidia/hpc_sdk. The repo,
# gfortran and OpenMPI/UCX layers above are kept (small). The NVSHMEM ldconfig
# and profile.d step below then finds no lib dirs and only logs its warning.
RUN if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: skipping NVIDIA HPC SDK (no cuFFTMp)"; exit 0; fi && \
    apt-get update -y && \
    apt-get -o APT::Status-Fd=2 -o Debug::pkgAcquire::Progress=1 -o DPKG::Progress-Fancy=1 install -y --no-install-recommends nvhpc-26-1-cuda-multi && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

ENV UCX_HOME=/opt/ucx
ENV OMPI_HOME=/opt/openmpi
ENV NVHPC_ROOT=/opt/nvidia/hpc_sdk
ENV NVHPC_COMM_LIBS=/opt/nvidia/hpc_sdk/Linux_x86_64/26.1/comm_libs
ENV PATH=/opt/openmpi/bin:$PATH
ENV LD_LIBRARY_PATH=/opt/openmpi/lib:/opt/ucx/lib:${NVHPC_COMM_LIBS}/nvshmem_cufftmp_compat/lib:${NVHPC_COMM_LIBS}/12.2/nvshmem_cufftmp_compat/lib:${NVHPC_COMM_LIBS}/12.9/nvshmem_cufftmp_compat/lib:${NVHPC_COMM_LIBS}/nvshmem/lib:${NVHPC_COMM_LIBS}/12.2/nvshmem/lib:${NVHPC_COMM_LIBS}/12.9/nvshmem/lib:$LD_LIBRARY_PATH
# sm BTL fails in Docker; vader provides on-node shared memory instead.
ENV OMPI_MCA_btl=vader,self,tcp
ENV OMPI_MCA_btl_base_warn_component_unused=0

# XFCE is started by supervisord with environment= (subset only); desktop shells do not inherit Docker ENV.
RUN echo 'export OMPI_MCA_btl=vader,self,tcp' > /etc/profile.d/openmpi-mca.sh && \
    echo 'export OMPI_MCA_btl_base_warn_component_unused=0' >> /etc/profile.d/openmpi-mca.sh && \
    echo 'export OMPI_MCA_btl=vader,self,tcp' >> /home/aXonian/.bashrc && \
    echo 'export OMPI_MCA_btl_base_warn_component_unused=0' >> /home/aXonian/.bashrc && \
    echo 'export OMPI_MCA_btl=vader,self,tcp' >> /home/aXonian/.profile && \
    echo 'export OMPI_MCA_btl_base_warn_component_unused=0' >> /home/aXonian/.profile

# Ensure NVSHMEM runtime libraries are discoverable (libnvshmem_host.so.*)
# Add all nvshmem lib dirs so gmx works in desktop terminals (e.g. 12.2 vs 12.9).
RUN set -e; \
  NVSHMEM_DIRS="$(ls -d \
    /opt/nvidia/hpc_sdk/Linux_x86_64/*/comm_libs/nvshmem*/lib \
    /opt/nvidia/hpc_sdk/*/comm_libs/nvshmem*/lib \
    /opt/nvidia/hpc_sdk/*/comm_libs/*/nvshmem*/lib 2>/dev/null | sort -u)" && \
  if [ -n "$NVSHMEM_DIRS" ]; then \
    echo "$NVSHMEM_DIRS" > /etc/ld.so.conf.d/nvshmem.conf && \
    ldconfig && \
    NVSHMEM_LD_PATH="$(echo "$NVSHMEM_DIRS" | tr '\n' ':')"; \
    NVSHMEM_LD_PATH="${NVSHMEM_LD_PATH%:}"; \
    printf '%s\n' "export LD_LIBRARY_PATH=\"${NVSHMEM_LD_PATH}:\$LD_LIBRARY_PATH\"" > /etc/profile.d/nvshmem.sh && \
    printf '%s\n' "export LD_LIBRARY_PATH=\"${NVSHMEM_LD_PATH}:\$LD_LIBRARY_PATH\"" >> /home/aXonian/.bashrc && \
    printf '%s\n' "export LD_LIBRARY_PATH=\"${NVSHMEM_LD_PATH}:\$LD_LIBRARY_PATH\"" >> /home/aXonian/.profile; \
  else \
    echo "WARNING: NVSHMEM lib dir not found under /opt/nvidia/hpc_sdk" >&2; \
  fi

# Ensure nvcc (CUDA) is in PATH for desktop terminals (profile.d + .bashrc + .profile)
RUN echo 'export PATH="/usr/local/cuda/bin:$PATH"' > /etc/profile.d/cuda.sh && \
    echo 'export PATH="/usr/local/cuda/bin:$PATH"' >> /home/aXonian/.bashrc && \
    echo 'export PATH="/usr/local/cuda/bin:$PATH"' >> /home/aXonian/.profile

# Install GROMACS (release-2026, MPI-enabled)
# DEGRADED when AXONOS_SKIP_HEAVY=1: with no HPC SDK there is no cuFFTMp, so
# GROMACS is configured with -DGMX_USE_CUFFTMP=OFF. CUDA, OpenMP and OpenMPI
# stay on; only multi-GPU PME decomposition (GMX_USE_CUFFTMP) is unavailable.
# A missing cuFFTMp is still a hard build error in the full (default) build.
# SKIPPED when AXONOS_SKIP_HEAVY=1: GROMACS entirely (no MPI, no cuFFTMp in the slim image); the cuFFTMp-off fallback inside only matters if the SDK alone is missing.
RUN if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: skipping GROMACS"; exit 0; fi && \
    apt update && apt install -y \
    && apt clean && \
    git clone --branch release-2026 --depth 1 https://github.com/gromacs/gromacs.git /opt/gromacs-src && \
    CUFFTMP_INCLUDE="$(find /opt/nvidia/hpc_sdk /usr/local/cuda -type f -iname 'cufft*mp*.h' 2>/dev/null | head -n 1)" && \
    CUFFTMP_LIBRARY="$(find /opt/nvidia/hpc_sdk /usr/local/cuda -type f -iname 'libcufft*mp*.so*' 2>/dev/null | head -n 1)" && \
    CUFFTMP_ROOT="$(dirname "${CUFFTMP_INCLUDE}")/.." && \
    if [ -z "$CUFFTMP_INCLUDE" ] || [ -z "$CUFFTMP_LIBRARY" ]; then \
      if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then \
        echo "AXONOS_SKIP_HEAVY=1: building GROMACS without cuFFTMp (no GPU PME decomposition)"; \
        CUFFTMP_FLAGS="-DGMX_USE_CUFFTMP=OFF"; \
      else \
        echo "cuFFTMp not found under /opt/nvidia/hpc_sdk; check NVHPC install" >&2; \
        find /opt/nvidia/hpc_sdk -maxdepth 4 -type d 2>/dev/null || true; \
        exit 1; \
      fi; \
    else \
      CUFFTMP_FLAGS="-DGMX_USE_CUFFTMP=ON -DcuFFTMp_ROOT=${CUFFTMP_ROOT} -DcuFFTMp_INCLUDE_DIR=$(dirname "${CUFFTMP_INCLUDE}") -DcuFFTMp_LIBRARY=${CUFFTMP_LIBRARY}"; \
    fi && \
    cmake -S /opt/gromacs-src -B /opt/gromacs-build \
      -DGMX_BUILD_OWN_FFTW=ON \
      -DREGRESSIONTEST_DOWNLOAD=OFF \
      -DGMX_GPU=CUDA \
      # Library MPI (OpenMPI): use mpirun / -gpu_id for multi-rank; mdrun -ntmpi is invalid.
      -DGMX_MPI=ON \
      -DGMX_OPENMP=ON \
      ${CUFFTMP_FLAGS} \
      -DCUDAToolkit_ROOT=/usr/local/cuda \
      -DCMAKE_CUDA_ARCHITECTURES="${GMX_CUDA_ARCHS}" \
      -DCMAKE_INSTALL_PREFIX=/opt/gromacs && \
    cmake --build /opt/gromacs-build -j"$(nproc)" && \
    cmake --install /opt/gromacs-build && \
    echo "/opt/gromacs/lib" > /etc/ld.so.conf.d/gromacs.conf && ldconfig && \
    ln -s /opt/gromacs/bin/gmx_mpi /usr/local/bin/gmx && \
    ln -s /opt/gromacs/bin/gmx_mpi /usr/local/bin/gmx_mpi && \
    echo 'source /opt/gromacs/bin/GMXRC' > /etc/profile.d/gromacs.sh && \
    echo 'source /opt/gromacs/bin/GMXRC' >> /home/$USER/.bashrc && \
    rm -rf /opt/gromacs-src /opt/gromacs-build && \
    echo '[Desktop Entry]\nName=GROMACS (MPI)\nExec=bash -lc "gmx"\nIcon=applications-science\nType=Application\nTerminal=true\nCategories=Science;' \
    > /usr/share/applications/gromacs.desktop    

# Install PyMOL (open-source from conda-forge; commercial use permitted under its license)
# See docs/PYMOL_LICENSE.md and LEGAL.md for notice and trademark.
# SKIPPED when AXONOS_SKIP_HEAVY=1: Miniconda + PyMOL (~3 GB); the pymol.desktop sed below is guarded.
RUN if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: skipping Miniconda and PyMOL"; exit 0; fi && \
    apt update && apt install -y wget && \
    wget -q https://repo.anaconda.com/miniconda/Miniconda3-latest-Linux-x86_64.sh -O /tmp/miniconda.sh && \
    bash /tmp/miniconda.sh -b -p /opt/conda && \
    rm /tmp/miniconda.sh && \
    /opt/conda/bin/conda install --override-channels -c conda-forge -y pymol-open-source && \
    ln -sf /opt/conda/bin/pymol /usr/local/bin/pymol && \
    echo '[Desktop Entry]\nName=PyMOL (open-source)\nComment=Molecular visualization (includes PyMOL(TM) source code)\nExec=pymol\nIcon=applications-science\nType=Application\nCategories=Science;Chemistry;\nStartupNotify=true' \
    > /usr/share/applications/pymol.desktop && \
    chmod 644 /usr/share/applications/pymol.desktop && \
    mkdir -p /usr/share/doc/pymol-open-source && \
    apt clean && rm -rf /var/lib/apt/lists/*
COPY docs/PYMOL_LICENSE.md /usr/share/doc/pymol-open-source/LICENSE

# Install AxonAI
WORKDIR /opt
COPY axonos_assistant /opt/axonos_assistant
RUN cd /opt/axonos_assistant && \
    /usr/bin/python3 -m pip install -r requirements.txt && \
    chmod +x main.py && \
    cp axonos-assistant.desktop /usr/share/applications/ && \
    chown -R $USER:$USER /opt/axonos_assistant && \
    install -d -o root -g root -m 0755 /etc/axonos-opencode /etc/axonos-opencode/opencode /etc/axonos-opencode/opencode/plugins /var/empty/axonos-opencode && \
    install -d -o $USER -g $USER -m 0700 /var/lib/axonos-opencode/data /var/lib/axonos-opencode/state /var/cache/axonos-opencode && \
    install -o root -g root -m 0644 opencode.json /etc/axonos-opencode/opencode.json && \
    install -o root -g root -m 0644 desktop-shell-env.js /etc/axonos-opencode/opencode/plugins/desktop-shell-env.js

# Install Talk to K Assistant
COPY talk_to_k /opt/talk_to_k
RUN cd /opt/talk_to_k && \
    /usr/bin/python3 -m pip install -r requirements.txt && \
    chmod +x main.py && \
    cp talk-to-k.desktop /usr/share/applications/ && \
    chown -R $USER:$USER /opt/talk_to_k

# Copy launcher icons for panel
RUN mkdir -p /usr/share/pixmaps && \
    chmod 755 /usr/share/pixmaps
COPY novnc-theme/axonos_assistant.png /usr/share/pixmaps/axonos_assistant.png
COPY novnc-theme/talk_to_k.png /usr/share/pixmaps/talk_to_k.png
RUN chmod 644 /usr/share/pixmaps/axonos_assistant.png /usr/share/pixmaps/talk_to_k.png

# Install AxonAI UI font
RUN apt-get update && apt-get install -y wget fontconfig && \
    mkdir -p /usr/share/fonts/truetype/orbitron && \
    wget -O /usr/share/fonts/truetype/orbitron/Orbitron.ttf https://github.com/google/fonts/raw/main/ofl/orbitron/Orbitron%5Bwght%5D.ttf && \
    fc-cache -f -v

# OpenCL configuration
RUN mkdir -p /etc/OpenCL/vendors && \
    echo "libnvidia-opencl.so.1" > /etc/OpenCL/vendors/nvidia.icd
RUN ln -s /usr/lib/x86_64-linux-gnu/libOpenCL.so.1 /usr/lib/libOpenCL.so
ENV NVIDIA_VISIBLE_DEVICES=all
ENV NVIDIA_DRIVER_CAPABILITIES=graphics,utility,compute,display
ENV __GLX_VENDOR_LIBRARY_NAME=nvidia
ENV LIBGL_DRI3_DISABLE=1

# VirtualGL: GPU-accelerated OpenGL for apps (e.g. PyMOL) over VNC. Uses X :0 with nvidia driver.
# PackageCloud has no jammy repo; install the official VirtualGL 3.0.2 release package.
RUN apt update && apt install -y wget libxv1 && \
    wget \
      --progress=dot:giga \
      --timeout=30 \
      --read-timeout=30 \
      --tries=5 \
      --waitretry=5 \
      --retry-connrefused \
      --retry-on-http-error=429,500,502,503,504 \
      "https://github.com/VirtualGL/virtualgl/releases/download/3.0.2/virtualgl_3.0.2_amd64.deb" \
      -O /tmp/virtualgl.deb && \
    echo "8a97cb655a350ffcb46007125b438bee1db3bbdecb15458937dfaa0a4e253fe1  /tmp/virtualgl.deb" | sha256sum -c - && \
    apt install -y /tmp/virtualgl.deb && \
    rm /tmp/virtualgl.deb && \
    apt clean && rm -rf /var/lib/apt/lists/*
COPY xorg.conf.nvidia /etc/X11/xorg.conf.nvidia
COPY scripts/start-xorg-nvidia.sh /usr/local/bin/start-xorg-nvidia.sh
COPY scripts/resolve-nvidia-driver-pkg-version.sh /usr/local/bin/resolve-nvidia-driver-pkg-version.sh
COPY scripts/install-nvidia-xorg-userspace.sh /usr/local/bin/install-nvidia-xorg-userspace.sh
COPY scripts/plan-nvidia-userspace.py /usr/local/bin/plan-nvidia-userspace.py
RUN chmod +x /usr/local/bin/start-xorg-nvidia.sh /usr/local/bin/resolve-nvidia-driver-pkg-version.sh /usr/local/bin/install-nvidia-xorg-userspace.sh && \
    echo 'export VGL_DISPLAY=:0' > /etc/profile.d/virtualgl.sh && \
    echo 'export __GLX_VENDOR_LIBRARY_NAME=nvidia' >> /etc/profile.d/virtualgl.sh && \
    echo 'export LIBGL_DRI3_DISABLE=1' >> /etc/profile.d/virtualgl.sh && \
    echo 'export VGL_DISPLAY=:0' >> /home/$USER/.bashrc && \
    echo 'export __GLX_VENDOR_LIBRARY_NAME=nvidia' >> /home/$USER/.bashrc && \
    echo 'export LIBGL_DRI3_DISABLE=1' >> /home/$USER/.bashrc

# PyMOL desktop: use vglrun so OpenGL runs on GPU (X :0) when container is run with --gpus all
# pymol.desktop does not exist when AXONOS_SKIP_HEAVY=1 skipped PyMOL.
RUN if [ -f /usr/share/applications/pymol.desktop ]; then sed -i 's#^Exec=pymol$#Exec=bash -c "vglrun pymol 2>/dev/null || pymol"#' /usr/share/applications/pymol.desktop; fi

# Keep the conda prefix OFF the interactive PATH: shell python/python3 must be
# /usr/bin/python3 (torch + CUDA + the image's pip packages). PyMOL is the only
# conda consumer and is reached via the /usr/local/bin/pymol symlink, not PATH.
# Sweeps any conda PATH lines left by earlier layers.
RUN rm -f /etc/profile.d/conda.sh && \
    for f in /home/aXonian/.bashrc /home/aXonian/.profile /root/.bashrc; do \
        [ -f "$f" ] && sed -i '\#/opt/conda/bin#d' "$f"; \
    done; \
    ! grep -rq '/opt/conda/bin' /etc/profile.d /home/aXonian/.bashrc \
        /home/aXonian/.profile /root/.bashrc 2>/dev/null

# Install Terminator (in universe; enable repo + update in same layer)
RUN apt-get update && apt-get install -y terminator && rm -rf /var/lib/apt/lists/*

# OpenSSH server for the direct-SSH session toggle (AXGT_SSH_ENABLED=true). Such
# sessions skip the X desktop/WebRTC capture entirely and expose only sshd;
# startup.sh writes the user's authorized_keys and (persistent) host keys at
# runtime. Baked-in default host keys are removed so each deployment generates
# its own rather than shipping a shared, publicly-known fingerprint.
RUN apt-get update && apt-get install -y --no-install-recommends openssh-server && \
    mkdir -p /var/run/sshd && \
    rm -f /etc/ssh/ssh_host_* && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

# AxonOS Console login banner. The Ubuntu MOTD ("Welcome to Ubuntu…", "This
# system has been minimized…") is emitted by pam_motd from /etc/update-motd.d on
# SSH login (sshd's PrintMotd no does not suppress it — PAM does). Remove that
# dynamic boilerplate + the legal notice and ship a static AxonOS banner.
COPY scripts/axonos-motd /etc/motd
RUN rm -f /etc/update-motd.d/* /etc/legal
# The browser terminal execs "bash --login" on a raw PTY (terminal_agent.py) —
# no sshd/PAM, so pam_motd never runs there. This profile.d snippet prints the
# banner for interactive non-SSH login shells only.
COPY scripts/axonos-motd-profile.sh /etc/profile.d/99-axonos-motd.sh
# Concurrent sessions of one wallet share the home volume; this wrapper falls
# back to a per-session Firefox profile when the shared one is locked by a
# sibling session (see scripts/axonos-firefox-wrapper.sh). /usr/local/bin
# precedes /usr/bin on PATH, so desktop entries that Exec=firefox pick it up.
COPY scripts/axonos-firefox-wrapper.sh /usr/local/bin/firefox
RUN chmod 0755 /usr/local/bin/firefox

# Switch to aXonian user
USER $USER
WORKDIR /home/$USER

# Disable session saving to avoid stale session hang
RUN mkdir -p /home/$USER/.config/xfce4/xfconf/xfce-perchannel-xml && \
    echo -e '<channel name="xfce4-session" version="1.0">\n  <property name="General">\n    <property name="SaveOnExit" type="bool" value="false"/>\n  </property>\n</channel>' \
    > /home/$USER/.config/xfce4/xfconf/xfce-perchannel-xml/xfce4-session.xml

# Default terminal emulator: Terminator (Open in Terminal, keyboard shortcut, etc.)
RUN mkdir -p /home/$USER/.config/xfce4 && \
    printf '%s\n' '[Terminal Emulator]' 'TerminalEmulator=terminator' > /home/$USER/.config/xfce4/helpers.rc

# Configure VNC
RUN --mount=type=secret,id=axonos_password,required=true \
    test -n "${AXONOS_CREDENTIAL_CACHE_NONCE:?fresh build nonce required}" && \
    test -s /run/secrets/axonos_password && \
    mkdir -p /home/$USER/.vnc && \
    echo -e '#!/bin/bash\nexport VGL_DISPLAY=:0\nxrdb $HOME/.Xresources\nstartxfce4 &' > /home/$USER/.vnc/xstartup && \
    chmod +x /home/$USER/.vnc/xstartup && \
    { cat /run/secrets/axonos_password; printf '\n'; } | vncpasswd -f > /home/$USER/.vnc/passwd && \
    chmod 600 /home/$USER/.vnc/passwd && \
    touch /home/$USER/.Xresources && \
    chown -R $USER:$USER /home/$USER/.vnc /home/$USER/.Xresources /home/$USER/.config

# Switch back to root for final setup
USER root

# Install WhiteSur GTK Theme (macOS-like theme)
# NOTE: WhiteSur's install.sh runs under `set -Eeo pipefail` with an ERR trap, so a
# single benign non-zero command aborts the whole script even though the theme builds
# fine. Two things matter here:
#   1. We pre-install libglib2.0-dev-bin (provides glib-compile-resources). Otherwise
#      install.sh tries to auto-install it at runtime via prepare_install_apt_packages,
#      which has an upstream bug: it returns 1 *after a successful* apt install (its last
#      statement is `[[ "$status" == "100" ]]`), tripping the ERR trap and killing the
#      build before any theme is produced.
#   2. USER/HOME are set because the build has no login session; install.sh's `logname`
#      fallback resolves to an empty $USER otherwise, failing under pipefail.
# Even with deps satisfied, install.sh can still exit non-zero on a harmless late step,
# so we don't gate on its exit code — we gate on the theme files actually existing.
RUN apt update && apt install -y \
    sassc optipng inkscape libcanberra-gtk-module libcanberra-gtk3-module \
    gtk2-engines-murrine gtk2-engines-pixbuf libxml2-utils libglib2.0-dev-bin git && \
    git clone https://github.com/vinceliuice/WhiteSur-gtk-theme.git --depth=1 /tmp/WhiteSur-gtk-theme && \
    cd /tmp/WhiteSur-gtk-theme && \
    chmod +x install.sh && \
    { USER=root HOME=/root DEBIAN_FRONTEND=noninteractive ./install.sh --silent-mode -d /usr/share/themes -n WhiteSur -c Dark -o normal -a normal || true; } && \
    test -f /usr/share/themes/WhiteSur-Dark/gtk-3.0/gtk.css && \
    ls -la /usr/share/themes/ | grep -i white && \
    cd / && \
    rm -rf /tmp/WhiteSur-gtk-theme && \
    apt remove -y sassc optipng inkscape libxml2-utils libglib2.0-dev-bin && \
    apt autoremove -y && \
    apt clean

# Set WhiteSur theme as default for XFCE (without changing wallpaper)
RUN mkdir -p /home/$USER/.config/xfce4/xfconf/xfce-perchannel-xml && \
    echo -e '<?xml version="1.0" encoding="UTF-8"?>\n<channel name="xfce4-desktop" version="1.0">\n  <property name="backdrop" type="empty">\n    <property name="screen0" type="empty">\n      <property name="monitorDVI-D-0" type="empty">\n        <property name="workspace0" type="empty">\n          <property name="color-style" type="int" value="0"/>\n          <property name="image-style" type="int" value="5"/>\n          <property name="last-image" type="string" value="/usr/share/desktop-base/active-theme/wallpaper/contents/images/1920x1080.svg"/>\n        </property>\n      </property>\n    </property>\n  </property>\n</channel>' \
    > /home/$USER/.config/xfce4/xfconf/xfce-perchannel-xml/xfce4-desktop.xml && \
    mkdir -p /etc/axonos/xfce4 && \
    cp /home/$USER/.config/xfce4/xfconf/xfce-perchannel-xml/xfce4-desktop.xml /etc/axonos/xfce4/xfce4-desktop.xml && \
    echo -e '<?xml version="1.0" encoding="UTF-8"?>\n<channel name="xfwm4" version="1.0">\n  <property name="general" type="empty">\n    <property name="theme" type="string" value="WhiteSur-Dark"/>\n  </property>\n</channel>' \
    > /home/$USER/.config/xfce4/xfconf/xfce-perchannel-xml/xfwm4.xml && \
    echo -e '<?xml version="1.0" encoding="UTF-8"?>\n<channel name="xsettings" version="1.0">\n  <property name="Net" type="empty">\n    <property name="ThemeName" type="string" value="WhiteSur-Dark"/>\n    <property name="IconThemeName" type="string" value="Adwaita"/>\n  </property>\n</channel>' \
    > /home/$USER/.config/xfce4/xfconf/xfce-perchannel-xml/xsettings.xml && \
    chown -R $USER:$USER /home/$USER/.config

# Startup and Supervisor
COPY scripts/prepare_session_config.py /usr/local/bin/prepare_session_config.py
COPY startup.sh /startup.sh
RUN chmod +x /startup.sh
COPY supervisord.conf /etc/supervisor/conf.d/supervisord.conf
COPY os.svg /usr/share/desktop-base/active-theme/wallpaper/contents/images/1920x1080.svg

# Set clean default XFCE panel layout (no power manager plugin)
COPY xfce4-panel.xml /etc/xdg/xfce4/panel/default.xml

# Copy GTK CSS for tooltip positioning (ensures tooltips appear above panel)
RUN mkdir -p /home/$USER/.config/gtk-3.0
COPY gtk-tooltip.css /home/$USER/.config/gtk-3.0/gtk.css
RUN chown -R $USER:$USER /home/$USER/.config/gtk-3.0

# Expose ports for noVNC, AXGT API, and IPFS
EXPOSE 6080
EXPOSE 8889

# Expose IPFS swarm port
EXPOSE 4001/tcp
# Expose IPFS swarm port (UDP)
EXPOSE 4001/udp
# Expose IPFS API port
EXPOSE 5001/tcp
# Expose IPFS Gateway port
EXPOSE 8080/tcp
# Expose IPFS Web UI port
EXPOSE 9090/tcp

# Apply AxonOS noVNC Theme
COPY novnc-theme/axonos-theme.css /usr/share/novnc/app/styles/
COPY novnc-theme/vnc.html /usr/share/novnc/
COPY --from=account-ui /account/account.js /usr/share/novnc/account/account.js
COPY novnc-theme/ui.js /usr/share/novnc/app/
COPY novnc-theme/app/x-attribution.js /usr/share/novnc/app/x-attribution.js
COPY novnc-theme/privacy-preferences.html /usr/share/novnc/privacy-preferences.html
COPY novnc-theme/app/privacy-preferences.js novnc-theme/app/privacy-preferences-entry.js /usr/share/novnc/app/
COPY novnc-theme/app/x-handoff-bridge.js /usr/share/novnc/app/x-handoff-bridge.js
COPY novnc-theme/app/vendor/intelligence/ /usr/share/novnc/app/vendor/intelligence/
COPY novnc-theme/app/intelligence.css /usr/share/novnc/app/intelligence.css
COPY novnc-theme/app/intelligence.js novnc-theme/app/gpu-credit-grants.js /usr/share/novnc/app/
COPY novnc-theme/app/fonts/ /usr/share/novnc/app/fonts/
COPY novnc-theme/app/webrtc/axonos-webrtc.js /usr/share/novnc/app/webrtc/axonos-webrtc.js
COPY novnc-theme/app/files/axonos-files.js /usr/share/novnc/app/files/axonos-files.js
COPY novnc-theme/app/terminal/ /usr/share/novnc/app/terminal/
COPY novnc-theme/app/vendor/xterm/ /usr/share/novnc/app/vendor/xterm/
COPY novnc-theme/icons/* /usr/share/novnc/app/images/icons/
COPY novnc-theme/icon.png /usr/share/novnc/icon.png
COPY novnc-theme/images/linux.svg /usr/share/novnc/app/images/linux.svg
COPY novnc-theme/telemetry.html /usr/share/novnc/
COPY novnc-theme/audio/ /usr/share/novnc/app/sounds/
COPY novnc-theme/axon-x.png /usr/share/novnc/axon-x.png

# Install AXGT Gate dependencies. Copy ONLY the manifest here so that editing gate
# code (COPY'd last, near the end of this Dockerfile) does not invalidate this layer
# or the heavy CUDA/PyTorch/apt layers below it — only the final cheap layer rebuilds.
COPY axonos_gate/requirements.txt /axonos_gate/requirements.txt
RUN /usr/bin/python3 -m pip install -r /axonos_gate/requirements.txt
# Later pip layers may upgrade to NumPy 2.x; re-pin so apt/system matplotlib + Spyder stay compatible.
# Constraints do not pull Spyder into the intentionally minimal CI image.
RUN timeout --kill-after=30s 15m /usr/bin/python3 -m pip install --no-cache-dir \
        -c /opt/axonos-build/scientific-python.txt numpy matplotlib pyparsing

# AXGT / gate configuration is provided via environment variables at runtime.

# Copy theme application script for manual testing
COPY apply_theme.sh /usr/local/bin/apply_theme.sh
RUN chmod +x /usr/local/bin/apply_theme.sh
COPY scripts/post_deploy_theme.sh /usr/local/bin/post_deploy_theme.sh
RUN chmod +x /usr/local/bin/post_deploy_theme.sh
COPY scripts/apply_theme_session.sh /usr/local/bin/apply_theme_session.sh
RUN chmod +x /usr/local/bin/apply_theme_session.sh
COPY scripts/reset_session.sh /usr/local/bin/reset_session.sh
RUN chmod +x /usr/local/bin/reset_session.sh
COPY scripts/fix-libglx-nvidia-symlink.sh /usr/local/bin/fix-libglx-nvidia-symlink.sh
RUN chmod +x /usr/local/bin/fix-libglx-nvidia-symlink.sh
RUN mkdir -p /home/aXonian/.config/autostart
COPY scripts/axonos-theme.desktop /home/aXonian/.config/autostart/axonos-theme.desktop
RUN chown -R aXonian:aXonian /home/aXonian/.config/autostart

# Install NVIDIA Xorg/OpenGL userspace driver (for GPU-backed Xorg :0)
# Keep this late in the Dockerfile to preserve cache for heavy build steps.
# NVIDIA_DRIVER_VERSION: major branch (e.g. 535) matching host `nvidia-smi`.
ARG NVIDIA_DRIVER_VERSION=580
# NVIDIA_DRIVER_PKG_VERSION: pin ALL of these Ubuntu restricted packages together (same madison version):
#   xserver-xorg-video-nvidia-*, libnvidia-gl-*, libnvidia-cfg1-*, libnvidia-common-*
# The CUDA base image often preinstalls newer libnvidia-cfg1 (e.g. 535.309) — without pinning cfg1/common,
# apt cannot downgrade to match host (e.g. 535.288). Use --allow-downgrades in the install line.
# If unset, apt picks the best package set available for the configured major branch.
# The runtime Xorg launcher repairs libglx.so after NVIDIA's container hook injects
# host-matched modules, so host patch updates do not leave this build-time link stale.
# Pinning is still recommended for reproducible builds (see env.example).
ARG NVIDIA_DRIVER_PKG_VERSION=
# Only install the Xorg + GL userspace pieces needed for GPU-backed Xorg :0.
# Avoid nvidia-utils to prevent overlayfs hardlink backup failures.
# install-nvidia-xorg-userspace.sh resolves a 4/4-package version (see resolve-nvidia-driver-pkg-version.sh).
# Native APT metadata supplies the complete pinned driver dependency closure.
# python3-apt is already required by software-properties-common above. Assert
# it here without invalidating the initial apt/heavy-science build layers.
RUN /usr/bin/python3 -c 'import apt, apt_pkg' && \
    NVIDIA_DRIVER_VERSION="${NVIDIA_DRIVER_VERSION}" NVIDIA_DRIVER_PKG_VERSION="${NVIDIA_DRIVER_PKG_VERSION}" \
    /usr/local/bin/install-nvidia-xorg-userspace.sh

# Fail fast if the NVIDIA GLX server module never landed (fix-libglx would be pointless).
# Jammy+ splits modules: xserver-xorg-video-nvidia-* ships nvidia_drv.so; libglxserver_nvidia is
# in libnvidia-gl-* — only checking the xserver package is a false negative. No shell $PKG / $$ here.
RUN ( dpkg -L "xserver-xorg-video-nvidia-${NVIDIA_DRIVER_VERSION}"; \
      dpkg -L "libnvidia-gl-${NVIDIA_DRIVER_VERSION}" ) 2>/dev/null | grep -q libglxserver_nvidia || \
    { echo "axonos: libglxserver_nvidia not in xserver-xorg-video-nvidia / libnvidia-gl (${NVIDIA_DRIVER_VERSION})"; \
      dpkg -l | grep -iE 'nvidia|xorg|mesa' || true; \
      echo "axonos: xserver-xorg-video-nvidia file list (tail):"; \
      dpkg -L "xserver-xorg-video-nvidia-${NVIDIA_DRIVER_VERSION}" 2>/dev/null | tail -20 || true; \
      echo "axonos: libnvidia-gl file list (tail):"; \
      dpkg -L "libnvidia-gl-${NVIDIA_DRIVER_VERSION}" 2>/dev/null | tail -20 || true; \
      exit 1; }

# Mesa's libglx.so can remain the default after early apt layers; Xorg then loads two GLX vendors
# ("Another vendor is already registered for screen 0") and SIGSEGVs. Keep this link on NVIDIA's
# unversioned runtime-managed target; start-xorg-nvidia.sh repairs and validates it again at startup.
# Script avoids Dockerfile RUN "$$VAR" (sh expands $$ to PID, e.g. 1GLX_EXT).
RUN /usr/local/bin/fix-libglx-nvidia-symlink.sh

ENV NVIDIA_DRIVER_CAPABILITIES=graphics,utility,compute,display,video

# WebRTC NVENC capture (late layer — keeps rebuilds fast when only app code changes above).
RUN apt-get update && apt-get install -y --no-install-recommends libxtst6 ffmpeg && \
    apt-get clean && rm -rf /var/lib/apt/lists/*

# Optional WebRTC native NvFBC capture helper.
# The Capture SDK archive is not committed; place NVIDIA_Capture_SDK_7_1_9.tgz
# under vendor/ before building to enable WEBRTC_CAPTURE_BACKEND=nvfbc.
COPY tools/nvfbc_nvenc_streamer.c /tmp/nvfbc_nvenc_streamer.c
COPY vendor/.gitkeep vendor/NVIDIA_Capture_SDK_7_1_9.tgz* /tmp/
RUN if [ -f /tmp/NVIDIA_Capture_SDK_7_1_9.tgz ]; then \
        mkdir -p /tmp/nvfbc-sdk && \
        tar -xzf /tmp/NVIDIA_Capture_SDK_7_1_9.tgz -C /tmp/nvfbc-sdk && \
        gcc -O2 -Wall \
            -I/tmp/nvfbc-sdk/Capture_Linux_v7.1.9/NvFBC/inc \
            /tmp/nvfbc_nvenc_streamer.c -lGL -lX11 -ldl \
            -o /usr/local/bin/nvfbc_nvenc_streamer && \
        rm -rf /tmp/nvfbc-sdk /tmp/NVIDIA_Capture_SDK_7_1_9.tgz; \
    else \
        echo "NVIDIA Capture SDK not found. Skipping optional NvFBC build."; \
    fi && \
    rm -f /tmp/nvfbc_nvenc_streamer.c /tmp/.gitkeep

# ---------------------------------------------------------------------------
# Environment templates (kept as late layers so the heavy scientific builds
# above retain their build cache). These back the landing-page template picker:
# each session auto-opens its hero app via apply_session_template.sh.
# ---------------------------------------------------------------------------

# PyTorch AI Lab: CUDA-enabled PyTorch stack. cu121 wheels run on the CUDA 12.2
# runtime base. JupyterLab is already installed above; add TensorBoard + Pandas.
# Versions are pinned: the index URL alone only fixes the CUDA channel, so an
# unrelated rebuild would silently pull a newer stack. These three move together
# and are smoke-tested on GPU (matmul, cuDNN conv + backward, AMP).
RUN pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cu121 \
        torch==2.5.1 torchvision==0.20.1 torchaudio==2.5.1 && \
    pip install --no-cache-dir tensorboard pandas

# Quantum ESPRESSO: DFT electronic-structure suite (provides pw.x), plus the
# XCrySDen visualizer and gnuplot referenced by the template card.
# SKIPPED when AXONOS_SKIP_HEAVY=1: Quantum ESPRESSO, XCrySDen and gnuplot (~1 GB).
RUN if [ "$AXONOS_SKIP_HEAVY" = "1" ]; then echo "AXONOS_SKIP_HEAVY=1: skipping Quantum ESPRESSO"; exit 0; fi && \
    apt-get update && apt-get install -y --no-install-recommends \
        quantum-espresso xcrysden gnuplot && \
    apt-get clean && rm -rf /var/lib/apt/lists/* && \
    printf '%s\n' \
        '[Desktop Entry]' \
        'Name=Quantum ESPRESSO' \
        'Comment=DFT electronic-structure suite (pw.x)' \
        'Exec=terminator -x bash -lc "echo Quantum ESPRESSO ready. Run pw.x to start.; exec bash"' \
        'Icon=applications-science' \
        'Type=Application' \
        'Terminal=false' \
        'Categories=Science;' \
        > /usr/share/applications/quantum-espresso.desktop

# Desktop launcher for JupyterLab (hero app for PyTorch AI Lab and BeakerX).
COPY scripts/open-jupyterlab.sh /usr/local/bin/open-jupyterlab.sh
RUN chmod +x /usr/local/bin/open-jupyterlab.sh && \
    printf '%s\n' \
        '[Desktop Entry]' \
        'Name=JupyterLab' \
        'Comment=Browser-based notebooks (PyTorch, BeakerX kernels)' \
        'Exec=/usr/local/bin/open-jupyterlab.sh' \
        'Icon=applications-development' \
        'Type=Application' \
        'Terminal=false' \
        'Categories=Development;Science;' \
        > /usr/share/applications/jupyterlab.desktop

# UGENE ships a CLI binary (ugenecl) alongside the GUI; expose it on PATH so the
# template card's `ugenecl` command works.
RUN if [ -x /opt/ugene-52.1/ugenecl ]; then ln -sf /opt/ugene-52.1/ugenecl /usr/local/bin/ugenecl; fi

# Per-session template launcher. Invoked from startup.sh after the desktop is up
# (not via XDG autostart — ~/.config/autostart is on the persistent home volume,
# which would shadow any baked-in entry).
COPY scripts/apply_session_template.sh /usr/local/bin/apply_session_template.sh
RUN chmod +x /usr/local/bin/apply_session_template.sh
# Shared CellModeller launcher used by both the template and the XFCE menu entry.
COPY scripts/cellmodeller-gui.sh /usr/local/bin/cellmodeller-gui
RUN chmod +x /usr/local/bin/cellmodeller-gui

# Desktop audio: headless PulseAudio null sink (no audio hardware in the
# container). Desktop apps render into axonos_out via /etc/pulse/client.conf;
# the WebRTC agent captures axonos_out.monitor (see [program:pulseaudio] in
# supervisord.conf and docs/WEBRTC.md "Audio"). Also install Speech Dispatcher
# client library (libspeechd2) and audacity (audio editing software)
RUN apt-get update && apt-get install -y --no-install-recommends \
        pulseaudio pulseaudio-utils libspeechd2 audacity && \
    apt-get clean && rm -rf /var/lib/apt/lists/*
COPY pulse-default.pa /etc/pulse/axonos-default.pa
COPY pulse-client.conf /etc/pulse/client.conf

# Fail the full build if any later pip/apt layer broke the scientific contract.
# Also attest NVIDIA coherence after the later ffmpeg/scientific/audio apt layers.
RUN /usr/bin/python3 /usr/local/bin/plan-nvidia-userspace.py verify \
        --manifest /usr/local/share/axonos/nvidia-userspace.txt
# No global PIP_CONSTRAINT is left behind to constrain users' runtime installs.
COPY scripts/check_scientific_python.py /opt/axonos-build/check_scientific_python.py
RUN if [ "$AXONOS_SKIP_HEAVY" != "1" ]; then \
        /usr/bin/python3 /opt/axonos-build/check_scientific_python.py \
            /opt/axonos-build/scientific-python.txt; \
    fi

# AXGT Gate application code — COPY'd LAST so editing gate .py rebuilds only this
# cheap layer (deps were installed earlier from requirements.txt; the heavy
# CUDA/PyTorch/apt layers above stay cached). Keep in sync with the
# axonos_gate/requirements.txt copy earlier in this Dockerfile.
COPY axonos_gate/ /axonos_gate/
RUN chmod +x /axonos_gate/*.py

# Start services
CMD ["/startup.sh"]
