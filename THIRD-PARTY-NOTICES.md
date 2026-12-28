# Third-party notices

The [MIT license](LICENSE) for Azure FDE covers original project code. Third-party
packages and artwork retain their own terms. Microsoft, Azure and draw.io are
trademarks of their respective owners. This independent project is not endorsed
by those vendors.

## Architecture diagrams

The Azure service artwork in `research/azure2.json` comes from the
[Azure2 library](https://github.com/jgraph/drawio/tree/a8eacfb7a481caaafceef5ab7dd7453d12bb1c50/src/main/webapp/img/lib/azure2)
in draw.io. The app uses the original artwork to illustrate architecture diagrams.
Microsoft permits copying, distributing and displaying the icons **only for
architectural diagrams, training materials or documentation** unless Microsoft
grants explicit permission. All other rights are reserved. Do not use the icons
as branding. See [Microsoft's icon terms](https://learn.microsoft.com/azure/architecture/icons/#icon-terms).
The Power BI icon is also covered by the
[Power Platform icon terms](https://learn.microsoft.com/power-platform/guidance/icons), which permit the same uses.

The [draw.io library terms](https://github.com/jgraph/drawio/blob/a8eacfb7a481caaafceef5ab7dd7453d12bb1c50/README.md#license)
also prohibit using the icon sets, stencils or derivatives as software assets in,
distributing them for use with, or incorporating them into Atlassian products or
products distributed through the Atlassian marketplace or plugin ecosystem without
explicit written permission. This restriction does not apply to end-user diagram
output. The draw.io application itself is not bundled.

Shapes for AWS services in a downloaded draw.io file use the names of shapes built
into draw.io. No AWS, Google Cloud, Oracle, GitHub or Anthropic artwork is bundled.

## Research guides

`fde/vendor_skills.json` contains research guides adapted from official public
repositories. Commands and tool instructions were removed and the text was shortened.
Each guide records its source file and commit.

| Source | License |
| --- | --- |
| [microsoft/azure-skills](https://github.com/microsoft/azure-skills) | MIT |
| [aws/agent-toolkit-for-aws](https://github.com/aws/agent-toolkit-for-aws) | Apache License 2.0 |
| [google/skills](https://github.com/google/skills) | Apache License 2.0 |
| [oracle/skills](https://github.com/oracle/skills) | Universal Permissive License 1.0 |
| [anthropics/skills](https://github.com/anthropics/skills), `claude-api` only | Apache License 2.0 |

The full license and notice texts are in `fde/vendor_licenses.txt` and are included in the
packages. AWS, Google Cloud, Oracle, GitHub and Anthropic are trademarks of their
owners, who do not endorse this project.

## Browser libraries

The website package contains the following unmodified browser libraries and
their license files. Source and notices are available from the linked projects.

| Component | License | File inside `packages/workspace.zip` |
| --- | --- | --- |
| [Marked 18.4.1](https://github.com/markedjs/marked/tree/v18.4.1) | MIT | `node_modules/marked/LICENSE` |
| [elkjs 0.12.2](https://github.com/kieler/elkjs) | Eclipse Public License 2.0 | `node_modules/elkjs/LICENSE.md` |

It also includes [MSAL Browser 4.30.0](https://github.com/AzureAD/microsoft-authentication-library-for-js/tree/dev/lib/msal-browser) under the MIT license, with its notice at `node_modules/@azure/msal-browser/LICENSE`.

## Fluent UI System Icons

Selected controls and documentation graphics use [Fluent UI System Icons](https://github.com/microsoft/fluentui-system-icons)
from `@fluentui/svg-icons` 1.1.347 under the following MIT license:

Copyright (c) 2020 Microsoft Corporation

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.