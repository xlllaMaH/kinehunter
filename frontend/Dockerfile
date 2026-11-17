# Сборка фронта (7.11): статические файлы кладутся в nginx, наружу его выставляет только TLS-прокси.
# Оба образа закреплены по digest: node 24.20.0 (alpine) для сборки и тот же nginx 1.30.6, что у proxy.

FROM node:24.20.0-alpine@sha256:e67514e5d0f6c46656005e1b693b2ec9d52e80b641307de684d4a015ba7a4eaf AS build
WORKDIR /app

# Зависимости строго по lock-файлу и без install-скриптов пакетов (см. .npmrc)
COPY package.json package-lock.json .npmrc ./
RUN npm ci --ignore-scripts

COPY . .
# tsc --noEmit и vite build: сборка падает, если типы не сходятся
RUN npm run build

FROM nginx:1.30.6-alpine@sha256:901e593c95dc85f5a729f5765516321366ef4ac401821431d408897e95287d0a
COPY nginx.conf /etc/nginx/conf.d/default.conf
COPY --from=build /app/dist /usr/share/nginx/html
EXPOSE 8080
