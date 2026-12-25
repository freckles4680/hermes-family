# Holds one account's network address and the firewall around it (compose.account.yaml).
FROM ubuntu:24.04
RUN apt-get update && apt-get install -y --no-install-recommends nftables python3 && rm -rf /var/lib/apt/lists/*
COPY firewall.py /firewall.py
ENTRYPOINT ["python3", "-I", "/firewall.py"]
