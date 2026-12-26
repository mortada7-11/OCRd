# 0008: One Compose host, installed from a bundle, with bubblewrap inside the CPU worker

- Status: Accepted
- Date: 2026-12-23

## Context

The target is one Linux host with a GPU and no internet access. CPU workers read hostile documents and start LibreOffice, but also need the database, the queue and storage.

## Decision

1. **LibreOffice stays in the CPU worker's image, in bubblewrap.** The container alone would leave LibreOffice on the network of the database. Bubblewrap takes that network away, but it needs five system calls that Docker's default seccomp profile blocks (`clone` with namespaces, `mount`, `pivot_root`, `umount2`, `unshare`). The CPU workers therefore run with Docker's profile plus these five, and on hosts with AppArmor with a profile that allows mounts. The cost is that a compromised worker can create user namespaces, which exposes more of the kernel. A separate converter without a network was the alternative; it would need another way to pass files and another service to watch.
2. **The workers have only internal networks, on which the host has no address.** Docker normally gives the host one, and containers can then reach every service that listens on it. The gateway mode `isolated` prevents that and needs Docker 28. Whatever the workers need outside the stack, such as webhook receivers or S3 storage elsewhere, takes an override file that gives them a way out, so opening it is a decision and not the default.
3. **Images are pinned by digest where they are pulled, and named by tag where they are installed.** Docker can lose an image's digest between `docker save` and `docker load`, so digests cannot be required on the target. There, a list of SHA-256 checksums covers every file of the bundle, and `pull_policy: never` keeps Compose from asking a registry.
4. **vLLM runs from its own published image**, with the repository's launcher mounted into it. The default image of the GPU worker therefore has no CUDA: it runs the layout and overlay models on the CPU, as measured in [ADR 0002](0002-phase-0-engine-overlay-choice.md). The cost is throughput per worker, which more workers make up for. `compose.cuda.yaml` replaces it with an image with the CUDA build of Paddle, for cards with enough memory beside vLLM. It is optional ([amendment of ADR 0002](0002-phase-0-engine-overlay-choice.md#amendment-2026-12-25-a-cuda-image-and-the-cpu-stays-the-default)): it is six times as large, does not start without a GPU, and most of NVIDIA's libraries in it are under NVIDIA's own terms. Its Paddle wheel comes from Paddle's index by address and hash, because PyPI does not have it.
5. **Secrets are files**, read through `<NAME>_FILE` settings, because environment variables show in `docker inspect`. Compose gives file secrets the permissions of the host's file, so they are readable for all, inside a directory that is closed to others.

## Consequences

- The host's kernel needs security updates, because it is what separates a worker from the host.
- Security updates for everything else arrive only with a new bundle ([updating](../deployment.md#update)).
- One host is a single point of failure. More GPUs or worker hosts can be added through the queue.
