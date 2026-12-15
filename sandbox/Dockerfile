ARG BASE_IMAGE=python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3
FROM ${BASE_IMAGE}
RUN --mount=type=bind,from=debs,source=/,target=/debs apt-get -y --no-install-recommends install /debs/*.deb \
 && rm -rf /var/lib/apt/lists/* /var/cache/apt/*
COPY requirements.txt /opt/avatar/requirements.txt
RUN --mount=type=bind,from=wheels,source=/,target=/wheels pip install --no-index --no-cache-dir --find-links=/wheels -r /opt/avatar/requirements.txt
COPY --from=cjk /NotoSansCJK-Regular.ttc /usr/local/share/fonts/NotoSansCJK-Regular.ttc
RUN sed -i '/^font.family[[:space:]]*:/d' "$(python -c 'import matplotlib; print(matplotlib.matplotlib_fname())')" \
 && printf '\nfont.family: Noto Sans CJK JP, DejaVu Sans\n' >> "$(python -c 'import matplotlib; print(matplotlib.matplotlib_fname())')" \
 && MPLCONFIGDIR=/opt/avatar/mpl-cache python -c 'from matplotlib import font_manager; font_manager.findfont("Noto Sans CJK JP", fallback_to_default=False)' \
 && chmod 0444 /opt/avatar/mpl-cache/* && chmod 0555 /opt/avatar/mpl-cache \
 && python -m compileall -q /usr/local/lib/python3.13 \
 && useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin sandbox \
 && chmod 0755 /run/lock && rmdir /var/tmp && ln -s /mnt/avatar-disk/workspace/.tmp /var/tmp \
 && rm -rf /tmp && ln -s /mnt/avatar-disk/workspace/.tmp /tmp && ln -s /mnt/avatar-disk/workspace/work /workspace
COPY --chmod=0444 runner_limits.py runner_metadata.py /opt/avatar/
COPY --chmod=0555 runner.py /opt/avatar/runner.py
RUN chmod 0444 /usr/local/share/fonts/NotoSansCJK-Regular.ttc && python -m compileall -q /opt/avatar && chmod -R a+rX /opt/avatar/__pycache__
ENV OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1 BLIS_NUM_THREADS=1 VECLIB_MAXIMUM_THREADS=1 OPENBLAS_NUM_THREADS=1
ENV MPLBACKEND=Agg MPLCONFIGDIR=/tmp/matplotlib HOME=/tmp/sandbox-home PYTHONDONTWRITEBYTECODE=1 TMPDIR=/tmp \
    PIP_NO_INDEX=1 PIP_FIND_LINKS=/opt/wheelhouse PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_CACHE_DIR=/tmp/pip-cache \
    PYTHONUSERBASE=/workspace/.local PATH=/workspace/.local/bin:/usr/local/bin:/usr/bin:/bin
USER 10001:10001
