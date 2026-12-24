FROM mcr.microsoft.com/devcontainers/universal:2

# mise installieren
COPY --from=ghcr.io/jdx/mise:latest \
    /usr/local/bin/mise /usr/local/bin/mise

# mise für den Codespaces-Benutzer aktivieren
USER codespace

RUN echo 'eval "$(mise activate bash)"' >> /home/codespace/.bashrc
