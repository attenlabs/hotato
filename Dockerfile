# The hotato MCP server in a container, for MCP directories that build and run
# servers from a Dockerfile (Glama). It installs hotato from this checkout and
# starts `hotato-mcp` over stdio: no port and no keys.
#
#   docker build -t hotato-mcp .
#   docker run -i --rm hotato-mcp
#
# To check your own recordings, mount them: docker run -i --rm -v "$PWD:/work" hotato-mcp
# For everyday use, `uvx hotato-mcp` needs no container.
FROM python:3.13-slim@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HOTATO_NO_BROWSER=1

WORKDIR /src
COPY pyproject.toml MANIFEST.in README.md README.pypi.md LICENSE NOTICE THIRD-PARTY-NOTICES.md ./
COPY LICENSES ./LICENSES
COPY src ./src
RUN pip install . && rm -rf /src \
 && useradd --create-home --uid 10001 hotato \
 && mkdir /work && chown hotato /work

USER hotato
WORKDIR /work
ENTRYPOINT ["hotato-mcp"]
