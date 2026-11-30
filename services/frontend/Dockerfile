# Stage 1: Build
FROM node:22-bookworm-slim AS builder

WORKDIR /app
COPY package.json package-lock.json ./
RUN npm ci
COPY . .
RUN npm run build

# Stage 2: Serve with nginx
FROM nginx:alpine

COPY --from=builder /app/dist /usr/share/nginx/html
COPY nginx.conf /etc/nginx/templates/default.conf.template
COPY --chmod=755 start-nginx.sh /usr/local/bin/start-nginx
RUN sed -i 's/\r$//' /usr/local/bin/start-nginx

EXPOSE 80

ENTRYPOINT ["/usr/local/bin/start-nginx"]
CMD ["nginx", "-g", "daemon off;"]
