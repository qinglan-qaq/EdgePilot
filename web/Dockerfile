FROM node:22-alpine

WORKDIR /app

# Demo-only Vite dev server for the opt-in `web` compose profile.
COPY web/package.json web/package-lock.json ./
RUN npm ci

COPY web/ .

EXPOSE 5173
CMD ["npm", "run", "dev", "--", "--host", "0.0.0.0"]
