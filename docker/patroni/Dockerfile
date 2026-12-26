# 只构建发布容器。与库容器共用解释器和系统库版本。
ARG DATABASE_IMAGE
FROM ${DATABASE_IMAGE}
RUN apt-get update && apt-get install -y --no-install-recommends python3-pip python3-dev \
 && pip3 install --no-cache-dir -U pip \
 && pip3 install --no-cache-dir --no-compile --target=/bundle/lib "patroni[etcd3]==4.1.1" psycopg2-binary \
 && mv /bundle/lib/bin /bundle/bin
COPY patroni.patch /opt/
RUN cd /bundle/lib && patch --forward --fuzz=0 -p0 < /opt/patroni.patch
COPY --from=quay.io/coreos/etcd:v3.5.17 /usr/local/bin/etcd /usr/local/bin/
COPY entrypoint.sh dcs_initialized.py on-role-change.sh /bundle/
COPY render.py patroni.yml publish.py supervise.py tls-init.sh /opt/
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/bundle/lib
ENTRYPOINT ["python3", "-u", "/opt/publish.py"]
