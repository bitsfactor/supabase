"""用本版的证书和集群配置读初始化登记。空集群与读不到必须分开。"""
import base64
import json
import ssl
import urllib.request

import yaml


def initialized(configuration):
    group = configuration['etcd3']
    context = ssl.create_default_context(cafile=group['cacert'])
    context.load_cert_chain(group['cert'], group['key'])
    key = f"{configuration['namespace'].rstrip('/')}/{configuration['scope']}/initialize"
    data = json.dumps({'key': base64.b64encode(key.encode()).decode()}).encode()
    errors = []
    for host in group['hosts'].split(','):
        try:
            request = urllib.request.Request(f"https://{host.strip()}/v3/kv/range", data=data,
                                             headers={'Content-Type': 'application/json'})
            with urllib.request.urlopen(request, context=context, timeout=4) as response:
                body = json.load(response)
            if body['header']['cluster_id']:
                return bool(body.get('kvs'))
        except (OSError, ValueError, KeyError) as error:
            errors.append(f'{host}: {error}')
    raise SystemExit('cannot read cluster initialization: ' + ', '.join(errors))


if __name__ == '__main__':
    with open('patroni.yml') as handle:
        print('initialized' if initialized(yaml.safe_load(handle)) else 'uninitialized')
