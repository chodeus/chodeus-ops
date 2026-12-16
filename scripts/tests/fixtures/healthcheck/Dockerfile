# smoke-reusables fixture: the smallest image whose HEALTHCHECK turns healthy.
# Unpinned on purpose (Renovate ignores tests/); the upgrade keeps the Trivy gate green.
FROM public.ecr.aws/docker/library/alpine:3.24
# smoke-reusables passes a new value each run, so the upgrade never comes from the build cache
ARG CACHE_BUST
RUN apk upgrade --no-cache
HEALTHCHECK --interval=3s --timeout=2s --start-period=1s --retries=2 CMD ["/bin/true"]
CMD ["sleep", "300"]
