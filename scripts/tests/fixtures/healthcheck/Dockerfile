# smoke-reusables fixture: the smallest image whose HEALTHCHECK turns healthy. From GHCR like the smoke's alpine.
# No package database on purpose: a distro image can fail the Trivy gate while one architecture's mirror is behind on a fix.
ARG BUSYBOX_IMAGE=ghcr.io/containerd/busybox:1.36@sha256:7b3ccabffc97de872a30dfd234fd972a66d247c8cfc69b0550f276481852627c
FROM ${BUSYBOX_IMAGE}
# smoke-reusables passes it: the build fails once docker-build stops handing build_args to the build.
ARG SMOKE_ARG
RUN test "$SMOKE_ARG" = passed
HEALTHCHECK --interval=3s --timeout=2s --start-period=1s --retries=2 CMD ["/bin/true"]
CMD ["sleep", "300"]
