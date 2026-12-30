#!/bin/sh
# 根据 MQTT_USERNAME / MQTT_PASSWORD 生成 Mosquitto 密码文件与最小 ACL。
# 生产部署请通过秘密管理注入强口令；本地开发可使用 .env.example 的演示值。
set -eu

: "${MQTT_USERNAME:?MQTT_USERNAME must be set}"
: "${MQTT_PASSWORD:?MQTT_PASSWORD must be set}"

PASSWD_FILE=/mosquitto/data/passwd
ACL_FILE=/mosquitto/data/acl

mkdir -p /mosquitto/data
# 自定义 entrypoint 跳过了镜像默认 entrypoint 的 chown；mosquitto 以 root
# 启动后会降权到 mosquitto(1883) 用户读取 passwd/写持久化文件。
chown -R mosquitto:mosquitto /mosquitto/data 2>/dev/null || true
rm -f "$PASSWD_FILE" "$ACL_FILE"
touch "$PASSWD_FILE"
chmod 600 "$PASSWD_FILE"
mosquitto_passwd -b "$PASSWD_FILE" "$MQTT_USERNAME" "$MQTT_PASSWORD"
printf 'user %s
topic readwrite edge/#
' "$MQTT_USERNAME" > "$ACL_FILE"
chown mosquitto:mosquitto "$PASSWD_FILE" "$ACL_FILE" 2>/dev/null || true
chmod 600 "$PASSWD_FILE" "$ACL_FILE"

exec /usr/sbin/mosquitto -c /mosquitto/config/mosquitto.conf
