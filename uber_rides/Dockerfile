ARG BUILD_FROM=alpine:3.20
FROM ${BUILD_FROM}

RUN apk add --no-cache python3

COPY uber_rides.py /uber_rides.py
COPY run.sh /run.sh
RUN chmod +x /run.sh

LABEL \
    org.opencontainers.image.title="Uber Rides Tracker" \
    org.opencontainers.image.description="Track Uber rides and spending from Gmail receipts as Home Assistant sensors" \
    org.opencontainers.image.source="https://github.com/Mack437/ha-uber-rides" \
    org.opencontainers.image.licenses="MIT"

CMD ["/run.sh"]
