# l2/git: git-daemon serving one bare repo per scenario under /srv/repos (push enabled)
ARG BASE
FROM ${BASE}
RUN apk add --no-cache git git-daemon && adduser -D -u 1000 l2 && mkdir -p /srv/repos && chown l2 /srv/repos
USER l2
ENV GIT_AUTHOR_NAME=l2 GIT_AUTHOR_EMAIL=l2@l2.invalid GIT_COMMITTER_NAME=l2 GIT_COMMITTER_EMAIL=l2@l2.invalid
EXPOSE 9418
ENTRYPOINT ["git", "daemon", "--reuseaddr", "--export-all", "--enable=receive-pack", "--base-path=/srv/repos", "/srv/repos"]
