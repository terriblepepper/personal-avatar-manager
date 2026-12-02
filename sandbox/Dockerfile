FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3
COPY requirements.txt /opt/avatar/requirements.txt
RUN --mount=type=bind,from=wheels,source=/,target=/wheels pip install --no-index --no-cache-dir --find-links=/wheels -r /opt/avatar/requirements.txt
COPY --from=cjk /NotoSansCJK-Regular.ttc /usr/local/share/fonts/NotoSansCJK-Regular.ttc
COPY --chmod=0555 runner.py /opt/avatar/runner.py
ARG SANDBOX_UID=10001
RUN printf '\nfont.family: Noto Sans CJK JP, DejaVu Sans\n' >> "$(python -c 'import matplotlib; print(matplotlib.matplotlib_fname())')" \
 && useradd --uid "$SANDBOX_UID" --no-create-home --shell /usr/sbin/nologin sandbox \
 && chmod 0755 /run/lock && rmdir /var/tmp && ln -s /mnt/avatar-disk/workspace/.tmp /var/tmp \
 && rm -rf /tmp && ln -s /mnt/avatar-disk/workspace/.tmp /tmp && ln -s /mnt/avatar-disk/workspace /workspace
ENV MPLBACKEND=Agg MPLCONFIGDIR=/tmp/matplotlib HOME=/tmp/sandbox-home PYTHONDONTWRITEBYTECODE=1 TMPDIR=/tmp
USER ${SANDBOX_UID}:${SANDBOX_UID}
