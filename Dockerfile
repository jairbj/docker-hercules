FROM debian:trixie AS builder
# Set by CI: HERCULES_REF=Release_x.y.z for releases, HERCULES_BRANCH=develop for develop.
# Both empty = default branch HEAD.
ARG HERCULES_BRANCH=""
ARG HERCULES_REF=""
# BuildKit sets TARGETARCH (amd64, arm64, ...). Fall back to uname for classic builders.
ARG TARGETARCH
RUN apt update \
    && apt install -y apt-utils \
    git net-tools wget curl sudo \
    time ncat build-essential cmake regina-rexx libregina3-dev \
    autoconf automake flex gawk m4 libtool \
    libcap2-bin libbz2-dev zlib1g-dev \
    && useradd -ms /bin/bash hercules \
    && adduser hercules sudo \
    && echo '%sudo ALL=(ALL) NOPASSWD:ALL' >> /etc/sudoers
USER hercules
WORKDIR /home/hercules
RUN cd ~ \
    && git clone https://github.com/wrljet/hercules-helper.git \
    && arch="${TARGETARCH:-}" \
    && if [ -z "$arch" ]; then \
         case "$(uname -m)" in \
           x86_64) arch=amd64 ;; \
           *) arch="$(uname -m)" ;; \
         esac; \
       fi \
    && if [ "$arch" = "amd64" ]; then \
         # Pin Skylake-W / W-2150B: AVX-512 F/CD/BW/DQ/VL, no VBMI or later ISA bits.
         # hercules-helper otherwise passes --enable-optimization=... -march=native.
         printf '\n# docker-hercules: linux/amd64 CPU target for Skylake-W hosts\nopt_configure_optimization="-g -g3 -ggdb3 -O3 -march=skylake-avx512"\n' \
           >> ~/hercules-helper/sdl-hyperion.conf; \
       fi \
    && mkdir herctest && cd herctest && \
    ~/hercules-helper/hercules-buildall.sh --auto --flavor=sdl-hyperion \
       ${HERCULES_BRANCH:+--git-branch=$HERCULES_BRANCH} \
       ${HERCULES_REF:+--git-commit=$HERCULES_REF}

FROM debian:trixie-slim
RUN apt update \
    && apt install -y libcap2-bin python3 \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -ms /bin/bash hercules
USER hercules
WORKDIR /home/hercules
ENV PATH="/home/hercules/herctest/herc4x/bin:${PATH}"
ENV LD_LIBRARY_PATH="/home/hercules/herctest/herc4x/lib"
COPY --from=builder /home/hercules/herctest/herc4x/ /home/hercules/herctest/herc4x
USER root
RUN setcap 'cap_sys_nice=eip' /home/hercules/herctest/herc4x/bin/hercules \
    && setcap 'cap_sys_nice=eip' /home/hercules/herctest/herc4x/bin/herclin \
    && setcap 'cap_net_admin+ep' /home/hercules/herctest/herc4x/bin/hercifc \
    && chown hercules:hercules /home/hercules/herctest/herc4x/bin/hercules
COPY console /opt/hercules-console
COPY entrypoint.sh /usr/local/bin/hercules-entrypoint
COPY hercules.cnf /etc/hercules/hercules.cnf
RUN chmod 755 /usr/local/bin/hercules-entrypoint /opt/hercules-console/server.py \
    && chown -R hercules:hercules /opt/hercules-console /etc/hercules
ENV CONSOLE_PORT=8080
ENV TN3270_PORT=3270
ENV TN3270_DEVICE=001F
EXPOSE 3270 8080
USER hercules
ENTRYPOINT ["/usr/local/bin/hercules-entrypoint"]
