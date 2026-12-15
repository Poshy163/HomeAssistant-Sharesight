# Sharesight brand assets

Home Assistant 2026.3 and later loads a custom integration's images from
`custom_components/sharesight/brand/`, ahead of the remote brands repository.
The integration bundles the existing Sharesight images so its branding is part
of the installation. No manifest setting is required.

The four PNG files are unmodified copies of the Sharesight assets in the
[Home Assistant brands repository](https://github.com/home-assistant/brands/tree/fe2c520bac5c0f35758ea40cf6c251ef671baf44/custom_integrations/sharesight),
retrieved on 22 October 2026. The pinned source commit is
`fe2c520bac5c0f35758ea40cf6c251ef671baf44`.

| File | Dimensions | Bytes |
| --- | --- | --- |
| `icon.png` | 256 × 256 | 9,823 |
| `icon@2x.png` | 512 × 512 | 27,269 |
| `logo.png` | 1069 × 256 | 20,982 |
| `logo@2x.png` | 2029 × 512 | 54,985 |

All images retain their original palette transparency. They meet Home
Assistant's icon and logo size requirements. There are no separate dark assets
in the upstream Sharesight directory, so Home Assistant uses the standard
fallback to these images. The Sharesight name and logos identify the service;
this project's software license does not grant rights to the Sharesight brand.

References:

- [Custom integrations can now ship their own brand images](https://contributors.home-assistant.io/blog/2026/02/24/brands-proxy-api/)
- [Integration brands and images](https://contributors.home-assistant.io/core/integrations/brands/)
