FROM {docker_image}

WORKDIR /testbed

RUN apt-get update && apt-get install -y git
RUN python3 -m pip install --no-cache-dir --user --no-deps --only-binary=:all: uv==0.7.13 \
    && /root/.local/bin/uv --version
RUN mkdir -p /logs

RUN git fetch && git checkout {instance_id}
