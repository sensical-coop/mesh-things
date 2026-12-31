# Always prefer setuptools over distutils
from setuptools import setup, find_packages

# To use a consistent encoding
from codecs import open
from os import path

import sys

if sys.version_info < (3, 10):
    sys.exit("mesh-things-server requires python 3.10")

REQUIREMENTS = [i.strip() for i in open("requirements.txt").readlines()]

setup(
    name='mesh-things-server',
    version='0.1.0',
    description='Ingest meshtastic data into kafka queues and influxDB',
    author='oscgonfer',
    license='AGPL-3.0-only',
    packages=find_packages(exclude=['mesh_things*']),
    keywords=['meshtastic', 'kafka', 'influxdb'],
    # project_urls=PROJECT_URLS,
    # long_description = open('README.md').read(),
    # long_description_content_type='text/markdown',
    install_requires=[REQUIREMENTS],
    setup_requires=['wheel'],
    python_requires=">=3.10",
    # include_package_data=True,
    # zip_safe=False
    entry_points={
        'console_scripts': [
            'create_topics=pipeline.create_topics:main',
            'mqtt_kafka_bridge=bridge.mqtt_kafka_bridge:main',
            'kafka_influx_writer=writer.kafka_influx_writer:main',
            'mesh_stats_writer=writer.mesh_stats_writer:main',
            'kafka_s3_writer=writer.kafka_s3_writer:main',
            'decode_consumer=pipeline.decode_consumer:main',
            'postprocessing_consumer=pipeline.postprocessing_consumer:main',
            'pattern_detection_consumer=pipeline.pattern_detection_consumer:main',
            'sink_dispatcher=pipeline.sink_dispatcher:main'
        ],
    },
)
