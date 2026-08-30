# Static frontend image for Deal Finder.
# Build with frontend/smart-deal-finder as the Docker build context.
# nginx listens on 0.0.0.0 and honors the platform-provided $PORT.
FROM nginx:1.27-alpine

ENV PORT=8080

# The official image renders /etc/nginx/templates/*.template with envsubst at
# startup, which is how ${PORT} becomes the real listen port.
COPY nginx.conf.template /etc/nginx/templates/default.conf.template

COPY index.html search.html wishlist.html history.html login.html migrate.html \
     script.js deal-navigation.js config.js style.css favicon.svg \
     /usr/share/nginx/html/

EXPOSE 8080
