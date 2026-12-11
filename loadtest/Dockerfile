# Wrapper around the official PerfTest image so it runs under OpenShift's random UID.
# Upstream ships perf-test.jar as mode 600 (owner-only), which the random UID cannot read.
FROM docker.io/pivotalrabbitmq/perf-test:latest
USER root
RUN chgrp -R 0 /perf_test && chmod -R g=u,o+r /perf_test
USER perf-test
