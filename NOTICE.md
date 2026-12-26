# Third-party notices

OCRd's own code is under the [MIT licence](LICENSE). The third-party software and models that it uses
or that come with it, listed here, keep their own licences.

OCRd installs these packages separately. Their distributions contain the
applicable licence texts and notices, including those of bundled libraries, with
[four exceptions](#packages-without-a-licence-file). These are the packages that OCRd uses
itself, and those they bring along whose licence asks for more than a notice.
`tests/test_notices.py` checks that none is missing. It reads the licences of installed packages from their
metadata. For those that only the GPU workers have, it has a list, and fails for a package that is not in it.

| Dependency | Licence or notice |
| --- | --- |
| [Pydantic](https://github.com/pydantic/pydantic) | MIT |
| [Pillow](https://github.com/python-pillow/Pillow) | MIT-CMU; see the distribution's licence for bundled image libraries |
| [pikepdf](https://github.com/pikepdf/pikepdf) | MPL-2.0; binary wheels include [qpdf](https://github.com/qpdf/qpdf) under Apache-2.0. See pikepdf's `third-party-licenses` for platform-specific components and other bundled works. |
| [WeasyPrint](https://github.com/Kozea/WeasyPrint) | BSD-3-Clause |
| [markdown-it-py](https://github.com/executablebooks/markdown-it-py) | MIT |
| [nh3](https://github.com/messense/nh3) | MIT |
| [lxml](https://github.com/lxml/lxml) | BSD-3-Clause; see the distribution for bundled library notices |
| [pytest](https://github.com/pytest-dev/pytest) (development) | MIT |
| [pypdfium2](https://github.com/pypdfium2-team/pypdfium2) | BSD-3-Clause and Apache-2.0; see its `BUILD_LICENSES` for PDFium and bundled components |
| [fontTools](https://github.com/fonttools/fonttools) | MIT; see `LICENSE.external` for third-party notices |
| [pydyf](https://github.com/CourtBouillon/pydyf) | BSD-3-Clause |
| [PaddleOCR](https://github.com/PaddlePaddle/PaddleOCR), [PaddleX](https://github.com/PaddlePaddle/PaddleX), and [PaddlePaddle](https://github.com/PaddlePaddle/Paddle) (primary OCR and overlay) | Apache-2.0; the [models](#models) are separate |
| [vLLM](https://github.com/vllm-project/vllm) (primary OCR server) | Apache-2.0 |
| [LibreOffice](https://www.libreoffice.org/) (DOC/DOCX conversion; system package run as a separate process) | MPL-2.0 |
| [bubblewrap](https://github.com/containers/bubblewrap) (conversion sandbox; system package run as a separate process) | LGPL-2.0-or-later |
| [util-linux](https://github.com/util-linux/util-linux) `prlimit` (conversion resource limits; system package run as a separate process) | GPL-2.0-or-later |
| [olefile](https://github.com/decalage2/olefile) (DOC structure checks) | BSD-2-Clause |
| [py3langid](https://github.com/adbar/py3langid) (French/English language detection) | BSD-3-Clause |
| [Boto3](https://github.com/boto/boto3) (S3 storage; `s3` extra) | Apache-2.0 |
| [FastAPI](https://github.com/fastapi/fastapi), [SQLAlchemy](https://github.com/sqlalchemy/sqlalchemy), [Alembic](https://github.com/sqlalchemy/alembic), [redis-py](https://github.com/redis/redis-py) (`redis`) and [h11](https://github.com/python-hyper/h11) (HTTP API and workers; `api` extra) | MIT |
| [Uvicorn](https://github.com/Kludex/uvicorn) and [python-dotenv](https://github.com/theskumar/python-dotenv) (`api`, `web` and `mcp` extras) | BSD-3-Clause |
| [Psycopg](https://github.com/psycopg/psycopg) (`psycopg` and `psycopg-binary`: PostgreSQL; `postgres` extra) | LGPL-3.0-only; the binary package includes PostgreSQL's client library and OpenSSL |
| [OpenTelemetry Python](https://github.com/open-telemetry/opentelemetry-python) (`opentelemetry-sdk`, `opentelemetry-exporter-otlp-proto-http` and `opentelemetry-exporter-otlp-proto-grpc`: traces and log export; `api`, `web` and `mcp` extras) | Apache-2.0 |
| [gRPC](https://github.com/grpc/grpc) (OTLP over gRPC; `api`, `web` and `mcp` extras) | Apache-2.0; see the distribution for bundled library notices |
| [Prometheus Python client](https://github.com/prometheus/client_python) (`prometheus-client`: metrics; `api`, `web` and `mcp` extras) | Apache-2.0 and BSD-2-Clause |
| [Starlette](https://github.com/Kludex/starlette), [Jinja2](https://github.com/pallets/jinja), [MarkupSafe](https://github.com/pallets/markupsafe) and [HTTPX2](https://github.com/pydantic/httpx2) (web UI; `web` extra) | BSD-3-Clause |
| [python-multipart](https://github.com/Kludex/python-multipart) (web UI; `web` extra) | Apache-2.0 |
| [MCP Python SDK](https://github.com/modelcontextprotocol/python-sdk) (`mcp`: MCP server; `mcp` extra, which also uses Starlette and HTTPX2) | MIT |
| [certifi](https://github.com/certifi/python-certifi) (root certificates; comes with other packages) | MPL-2.0 |
| [Pyphen](https://github.com/Kozea/Pyphen) (hyphenation; comes with WeasyPrint) | GPL-2.0-or-later, LGPL-2.1-or-later or MPL-1.1, at the recipient's choice |
| [crc32c](https://github.com/ICRAR/crc32c) (comes with PaddleX) | LGPL-2.1-or-later |
| [cssutils and encutils](https://github.com/jaraco/cssutils) (come with PaddleX) | LGPL-3.0-or-later |
| [python-bidi](https://github.com/MeirKriheli/python-bidi) (comes with PaddleX) | LGPL-3.0-or-later |
| [tqdm](https://github.com/tqdm/tqdm) (comes with PaddleX) | MPL-2.0 and MIT |
| [RustFS](https://github.com/rustfs/rustfs) (development: S3-compatible test server, run as a separate process) | Apache-2.0 |
| [fakeredis](https://github.com/cunla/fakeredis-py) (development) | BSD-3-Clause |
| [trustme](https://github.com/python-trio/trustme) (development) | MIT or Apache-2.0 |

### Packages without a licence file

The distributions of these four, all in the GPU workers' image only, name their licence in their metadata
but hold no text of it:

| Package | Licence |
| --- | --- |
| `bce-python-sdk`, `sentencepiece`, `tokenizers` | [Apache-2.0](deploy/licences/Apache-2.0.txt) |
| `latex2mathml` | MIT, below |

> MIT License
>
> Copyright (c) 2016 Ronie Martinez
>
> Permission is hereby granted, free of charge, to any person obtaining
> a copy of this software and associated documentation files (the "Software"),
> to deal in the Software without restriction, including without limitation
> the rights to use, copy, modify, merge, publish, distribute, sublicense,
> and/or sell copies of the Software, and to permit persons to whom the Software
> is furnished to do so, subject to the following conditions:
>
> The above copyright notice and this permission notice shall be included in
> all copies or substantial portions of the Software.
>
> THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
> EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO
> THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
> NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE
> LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION
> OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION
> WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.

### Engines that are not shipped

No package, image or bundle holds an engine whose licence or weights restrict their use, such as MinerU,
Marker, Surya or Chandra, or a library under the AGPL, such as PyMuPDF. The evaluation in `eval/`, which
is not shipped, also compared OvisOCR2 (Apache-2.0).

## Models

`deploy/fetch-models.sh` downloads these from [PaddlePaddle on Hugging Face](https://huggingface.co/PaddlePaddle)
at pinned revisions, and changes nothing in them: `PaddleOCR-VL-1.8`, `PP-DocLayoutV4`,
`PP-OCRv6_medium_det`, `PP-OCRv6_medium_rec` and `arabic_PP-OCRv5_mobile_rec`. Their model cards put all
five under Apache-2.0. The snapshots hold no text of the licence, so the bundle carries
[one](deploy/licences/Apache-2.0.txt), and `fetch-models.sh` puts a copy beside the models.

## Images of the Compose deployment

`deploy/Dockerfile` builds images on [Ubuntu](https://ubuntu.com/legal/intellectual-property-policy)
24.04. They hold the packages above and Ubuntu packages, whose licences are in `/usr/share/doc`
in each image. Whoever passes the images or a bundle on to others also distributes that software,
some of it under the GPL, LGPL and MPL. The images install these Ubuntu packages, which bring others along:

| Ubuntu package | Licence, in the main |
| --- | --- |
| `python3` | PSF-2.0 |
| `ca-certificates` | MPL-2.0 and GPL-2.0-or-later |
| `libreoffice-writer-nogui` (CPU worker) | MPL-2.0 |
| `bubblewrap` (CPU worker) | LGPL-2.0-or-later |
| `util-linux` (CPU worker) | GPL-2.0-or-later and LGPL-2.1-or-later |
| `libpango-1.0-0`, `libpangoft2-1.0-0` (CPU worker) | LGPL-2.0-or-later |
| `fonts-hosny-amiri`, `fonts-liberation`, `fonts-crosextra-carlito` (CPU worker) | SIL Open Font License 1.1 |
| `fonts-dejavu-core` (CPU worker) | Bitstream Vera licence |
| `libglib2.0-0t64` (GPU worker) | LGPL-2.1-or-later |
| `libgl1` (GPU worker) | MIT; brings Mesa, mostly MIT |
| `libgomp1` (GPU worker) | GPL-3.0-or-later with the GCC Runtime Library Exception |

The CPU worker's image adds the fonts Amiri, Liberation and
[Carlito](https://github.com/googlefonts/carlito) (SIL Open Font License 1.1) and
[DejaVu](https://dejavu-fonts.github.io/License.html). The optional image `gpu-worker-cuda` adds
NVIDIA's CUDA libraries (the `nvidia-*` and `cuda-*` packages in
`deploy/requirements/gpu-worker-cuda.txt`), most of them under
[NVIDIA's own terms](https://docs.nvidia.com/cuda/eula/index.html).

The deployment also runs these images, unmodified. Those of PostgreSQL and Valkey are built on Alpine
Linux and hold its packages, such as musl (MIT) and BusyBox (GPL-2.0-only).

| Image | Licence |
| --- | --- |
| [PostgreSQL](https://www.postgresql.org/about/licence/) | PostgreSQL License |
| [Valkey](https://github.com/valkey-io/valkey) | BSD-3-Clause |
| [RustFS](https://github.com/rustfs/rustfs) | Apache-2.0 |
| [vLLM](https://github.com/vllm-project/vllm) | Apache-2.0; the image includes NVIDIA CUDA libraries under [NVIDIA's own terms](https://docs.nvidia.com/cuda/eula/index.html) |

`deploy/seccomp-cpu-worker.json` and `deploy/apparmor-cpu-worker` are modified copies of the default
profiles of [Moby](https://github.com/moby/moby), under Apache-2.0.

## Bundled fonts

Reflowed PDF embeds subsets of [Amiri 1.000](https://github.com/aliftype/amiri/tree/1.000)
and [Liberation Serif 2.1.5](https://github.com/liberationfonts/liberation-fonts/tree/2.1.5).
The unmodified regular and bold fonts are distributed with their
[SIL Open Font License 1.1 and copyright notices](src/ocrd_v2/assets/OFL.txt).

## Bundled Swagger UI

The API's `/docs` page uses [Swagger UI 5.36.0](https://github.com/swagger-api/swagger-ui/tree/v5.36.0).
These files in `src/ocrd_v2/api/static/swagger-ui-5.36.0/` are unmodified copies from the npm package
[`swagger-ui-dist` 5.36.0](https://registry.npmjs.org/swagger-ui-dist/-/swagger-ui-dist-5.36.0.tgz)
(published integrity
`sha512-Lt6/Kb0gXmLdiabLhvso4VdJP9V7qJWB0zh0gzeXUV3+CMOTzMmvpJRSXN7EAjfwixwmoi9ezDbLHiexC7lA9A==`):

| File | Licence |
| --- | --- |
| `swagger-ui-bundle.js` | [Apache-2.0](src/ocrd_v2/api/static/swagger-ui-5.36.0/LICENSE), with its [copyright notice](src/ocrd_v2/api/static/swagger-ui-5.36.0/NOTICE); [the libraries in it](src/ocrd_v2/api/static/swagger-ui-5.36.0/swagger-ui-bundle.js.LICENSE.txt) are under MIT, BSD-3-Clause, and Apache-2.0 or MPL-2.0 |
| `swagger-ui.css` | Apache-2.0, as above; includes parts of [normalize.css](https://github.com/necolas/normalize.css) and [Tailwind CSS](https://github.com/tailwindlabs/tailwindcss) under MIT |
| `favicon-32x32.png` | Apache-2.0, as above |

## Bundled sRGB profile

`src/ocrd_v2/assets/srgb.icc` is generated using Little CMS through Pillow.
OCRd sets its header version, date and profile ID for reproducible PDF/A
output. Little CMS carries the following licence:

> Little Color Management System
>
> Copyright (c) 1998-2023 Marti Maria Saguer
>
> Permission is hereby granted, free of charge, to any person obtaining
> a copy of this software and associated documentation files (the "Software"),
> to deal in the Software without restriction, including without limitation
> the rights to use, copy, modify, merge, publish, distribute, sublicense,
> and/or sell copies of the Software, and to permit persons to whom the Software
> is furnished to do so, subject to the following conditions:
>
> The above copyright notice and this permission notice shall be included in
> all copies or substantial portions of the Software.
>
> THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
> EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO
> THE WARRANTIES OF MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND
> NONINFRINGEMENT. IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE
> LIABLE FOR ANY CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION
> OF CONTRACT, TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION
> WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
