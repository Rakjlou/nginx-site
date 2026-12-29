# Disposable Debian 12 machine with real systemd and nginx, used by test/e2e/run.sh.
# Built from published images only, so it needs no apt mirror:
# kindest/node is Debian 12 with systemd 252 and Python 3.11, as on the server.
FROM nginx:1.28-bookworm AS nginx
FROM python:3.11-bookworm AS tools
FROM jrei/systemd-debian:12 AS dbus

FROM kindest/node:v1.32.2
COPY --from=nginx /usr/sbin/nginx /usr/sbin/nginx
COPY --from=nginx /etc/nginx /etc/nginx
COPY --from=nginx /lib/systemd/system/nginx.service /lib/systemd/system/nginx.service
COPY --from=nginx /usr/lib/x86_64-linux-gnu/libpcre2-8.so.0 /usr/lib/x86_64-linux-gnu/
COPY --from=tools /usr/bin/git /usr/bin/ssh-keygen /usr/bin/
COPY --from=tools /usr/lib/git-core /usr/lib/git-core
COPY --from=dbus /usr/bin/dbus-daemon /usr/bin/
COPY --from=dbus /lib/systemd/system/dbus.service /lib/systemd/system/dbus.socket /lib/systemd/system/
COPY --from=dbus /usr/share/dbus-1/system.conf /usr/share/dbus-1/
COPY --from=dbus /lib/x86_64-linux-gnu/libdbus-1.so.3 /lib/x86_64-linux-gnu/libexpat.so.1 \
    /lib/x86_64-linux-gnu/libsystemd.so.0 /lib/x86_64-linux-gnu/libaudit.so.1 /lib/x86_64-linux-gnu/libcap-ng.so.0 \
    /lib/x86_64-linux-gnu/libapparmor.so.1 /lib/x86_64-linux-gnu/
COPY nginx.conf /etc/nginx/nginx.conf
COPY certbot /usr/local/bin/certbot
RUN rm -f /etc/nginx/conf.d/* \
    && (id messagebus || useradd --system --user-group --no-create-home --home-dir /nonexistent messagebus) \
    && mkdir -p /lib/systemd/system/sockets.target.wants \
    && ln -sf ../dbus.socket /lib/systemd/system/sockets.target.wants/dbus.socket \
    && mkdir -p /etc/nginx/sites-enabled /var/log/nginx /var/cache/nginx \
    && systemctl disable kubelet containerd >/dev/null 2>&1; \
    systemctl mask kubelet containerd undermount.service >/dev/null 2>&1; \
    systemctl enable nginx
ENTRYPOINT ["/sbin/init"]
STOPSIGNAL SIGRTMIN+3
