# Disposable Debian 12 machine with real systemd and nginx, used by test/e2e/run.sh.
# Built from published images only, so it needs no apt mirror:
# kindest/node is Debian 12 with systemd 252 and Python 3.11, as on the server.
FROM nginx:1.28-bookworm AS nginx
FROM python:3.11-bookworm AS tools

FROM kindest/node:v1.32.2
COPY --from=nginx /usr/sbin/nginx /usr/sbin/nginx
COPY --from=nginx /etc/nginx /etc/nginx
COPY --from=nginx /lib/systemd/system/nginx.service /lib/systemd/system/nginx.service
COPY --from=nginx /usr/lib/x86_64-linux-gnu/libpcre2-8.so.0 /usr/lib/x86_64-linux-gnu/
COPY --from=tools /usr/bin/git /usr/bin/ssh-keygen /usr/bin/
COPY --from=tools /usr/lib/git-core /usr/lib/git-core
COPY nginx.conf /etc/nginx/nginx.conf
COPY certbot /usr/local/bin/certbot
RUN rm -f /etc/nginx/conf.d/* \
    && mkdir -p /etc/nginx/sites-enabled /var/log/nginx /var/cache/nginx \
    && systemctl disable kubelet containerd >/dev/null 2>&1; \
    systemctl mask kubelet containerd undermount.service >/dev/null 2>&1; \
    systemctl enable nginx
ENTRYPOINT ["/sbin/init"]
STOPSIGNAL SIGRTMIN+3
