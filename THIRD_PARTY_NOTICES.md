# Third-party notices

Yasuho is licensed under the GNU Affero General Public License v3.0 (see
`LICENSE`). Some parts are derived from third-party code under other licenses,
listed here with their original notices.

## Backloggd-API

`cogs/community/profile/connectors/backloggd.py` contains a Python port of the
parsing logic of Backloggd-API (https://github.com/Qewertyy/Backloggd-API,
`src/lib/user.ts` and `src/utils/game.ts`), used under the MIT License:

```
MIT License

Copyright (c) 2023 Qewertyy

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
```

## Discord Embedded App SDK

`ressources/activity/sdk.js` is `@discord/embedded-app-sdk` 2.5.0 from npm, bundled
and minified without any change by esbuild 0.25.12:

```
echo "export { DiscordSDK } from '@discord/embedded-app-sdk';" > entry.js
esbuild entry.js --bundle --minify --format=esm --target=es2020 --outfile=sdk.js
```

The bundle contains the packages it depends on. `big-integer` is in the public
domain (Unlicense). The others are used under the MIT License:

```
@discord/embedded-app-sdk: Copyright (c) 2024 Discord Inc.
zod: Copyright (c) 2025 Colin McDonnell
uuid: Copyright (c) 2010-2020 Robert Kieffer and other contributors
eventemitter3: Copyright (c) 2014 Arnout Kazemier
decimal.js-light: Copyright (c) 2020 Michael Mclaughlin
lodash.transform: Copyright jQuery Foundation and other contributors
  <https://jquery.org/>, based on Underscore.js, copyright Jeremy Ashkenas,
  DocumentCloud and Investigative Reporters & Editors <http://underscorejs.org/>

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
```
