FROM learnedmachine/whisperx-asr-service:0.5.0@sha256:d7369c946aa14fbc316357a95d6378fcd2e20ec2144a37a7676c9f7981ef7059

RUN python3 -m pip install --no-cache-dir --no-deps onnx-asr==0.12.0
ADD --checksum=sha256:b447338955b6f4bbc19714593a3cb0e58dc858736335648eb1a0dcc7235206fb https://codeload.github.com/salute-developers/GigaAM/tar.gz/e9bbf2e773eedd217c6f0d3b89b9728c41332b7d /tmp/gigaam.tar.gz
RUN python3 -m pip install --no-cache-dir /tmp/gigaam.tar.gz && python3 -c 'import gigaam' && rm /tmp/gigaam.tar.gz
COPY nemo-speech-0.3.0-linux-x86_64-cpu.tar.gz /tmp/nemo.tar.gz
RUN echo "255f12b722ab15b2a38a51cf125d56e3fa97058b528f7e895b39d6a473deb06e  /tmp/nemo.tar.gz" | sha256sum -c - && mkdir -p /opt/nemo && tar -xzf /tmp/nemo.tar.gz -C /opt/nemo --strip-components=1 && rm /tmp/nemo.tar.gz
COPY runtime/ /workspace/gigaam_runtime/
COPY gigaam_backend.py /workspace/app/
COPY nemotron_backend.py /workspace/app/
COPY model-pack.json /workspace/gigaam-model-pack.json
COPY extend_pipeline.py /tmp/extend_pipeline.py
RUN python3 /tmp/extend_pipeline.py && rm /tmp/extend_pipeline.py && python3 -c 'import onnx_asr; from app import gigaam_backend'
