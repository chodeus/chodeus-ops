# smoke-reusables fixture: the smallest image whose HEALTHCHECK turns healthy. Unpinned on purpose (Renovate ignores tests/).
# No package database on purpose: a distro image can fail the Trivy gate while one architecture's mirror is behind on a fix.
FROM public.ecr.aws/docker/library/busybox:stable
HEALTHCHECK --interval=3s --timeout=2s --start-period=1s --retries=2 CMD ["/bin/true"]
CMD ["sleep", "300"]
