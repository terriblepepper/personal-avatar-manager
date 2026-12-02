FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3
COPY requirements.txt /opt/avatar/requirements.txt
RUN --mount=type=bind,from=wheels,source=/,target=/wheels pip install --no-index --no-cache-dir --find-links=/wheels -r /opt/avatar/requirements.txt
COPY --from=cjk /NotoSansCJK-Regular.ttc /usr/local/share/fonts/NotoSansCJK-Regular.ttc
COPY --chmod=0555 runner.py /opt/avatar/runner.py
RUN printf '\nfont.family: Noto Sans CJK JP, DejaVu Sans\n' >> "$(python -c 'import matplotlib; print(matplotlib.matplotlib_fname())')" \
 && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin sandbox \
 && chmod 0755 /run/lock && rmdir /var/tmp && ln -s /dev/shm /var/tmp \
 && rm -rf /tmp && ln -s /dev/shm /tmp && ln -s /dev/shm/workspace /workspace
ENV MPLBACKEND=Agg MPLCONFIGDIR=/tmp/matplotlib HOME=/tmp/sandbox-home PYTHONDONTWRITEBYTECODE=1 TMPDIR=/dev/shm
USER 10001:10001
