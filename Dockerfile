# RabbitMQ 4.1.6 on Erlang 27.3.4.6, pinned by digest so every build is identical.
FROM docker.io/library/rabbitmq:4.1.6-management@sha256:086ddfcf6bfce1f0a3fa0c107b4c4916f71a39992f62542f53402b66022eff2b

# management: web UI (15672) | prometheus: metrics (15692) | peer_discovery_k8s: cluster formation
RUN rabbitmq-plugins enable --offline \
      rabbitmq_management \
      rabbitmq_prometheus \
      rabbitmq_peer_discovery_k8s

# OpenShift runs containers as a random UID in group 0: give group 0 the owner's permissions.
RUN mkdir -p /etc/rabbitmq/conf.d && \
    chgrp -R 0 /var/lib/rabbitmq /etc/rabbitmq && \
    chmod -R g=u /var/lib/rabbitmq /etc/rabbitmq

ENV HOME=/var/lib/rabbitmq
