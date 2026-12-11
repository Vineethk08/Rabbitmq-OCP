# Pinned to match target: RabbitMQ 4.1.6 on Erlang 27.3.4.6
FROM rabbitmq:4.1.6-management

# Plugins baked into the image:
#  - management: web UI on 15672
#  - prometheus: metrics on 15692
#  - peer_discovery_k8s: lets StatefulSet replicas find each other and form one cluster
RUN rabbitmq-plugins enable --offline \
    rabbitmq_management \
    rabbitmq_prometheus \
    rabbitmq_peer_discovery_k8s

# OpenShift runs containers as a random UID that belongs to group 0 (root group).
# Give group 0 the same permissions as the owner so that random UID can write here.
RUN mkdir -p /var/lib/rabbitmq /etc/rabbitmq /etc/rabbitmq/conf.d && \
    chgrp -R 0 /var/lib/rabbitmq /etc/rabbitmq && \
    chmod -R g=u /var/lib/rabbitmq /etc/rabbitmq

ENV HOME=/var/lib/rabbitmq \
    RABBITMQ_ENABLED_PLUGINS_FILE=/etc/rabbitmq/enabled_plugins

EXPOSE 5672 15672 15692 25672 4369
