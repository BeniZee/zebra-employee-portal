FROM node:22-alpine
WORKDIR /app/backend
COPY backend/package.json ./
RUN npm install --omit=dev
COPY backend/server.js ./
COPY frontend/ ../frontend/
USER node
EXPOSE 3000
CMD ["node","server.js"]
