# Optional CUDA backend for bin/orion_basicpy.py. The default remains BaSiCPy 1.2.
FROM pytorch/pytorch:2.8.0-cuda12.8-cudnn9-runtime
RUN apt-get update && apt-get install -y --no-install-recommends procps \
    && rm -rf /var/lib/apt/lists/* \
    && python -m pip install --no-cache-dir \
       basicpy==2.0.0 torch-dct==0.1.6 numpy==1.26.4 scipy==1.12.0 \
       scikit-image==0.25.2 tifffile==2023.2.28 imagecodecs==2025.3.30 \
       hyperactive==4.8.0 gradient-free-optimizers==1.7.2 \
    && python -c 'from basicpy import BaSiC'
