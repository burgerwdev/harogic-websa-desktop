# Contributing to Harogic WebSA Desktop

Contributions are welcome!

## License

All contributions to `harogic-websa-desktop` are licensed under the [Apache License 2.0](LICENSE).

## Guidelines

1. **No proprietary binaries or build artifacts in Git**: Never commit HAROGIC SDK libraries, prebuilt binaries, OCI tarballs, or local caches (`build/`, `dist/`, `.cache/`).
2. **No hardcoded paths**: Build scripts and code must resolve dependencies via environment variables, standard system paths, or automatic downloads into `.cache/`.
3. **English comments, bilingual user docs**: Keep source comments, log messages, and commit messages in clear English. Keep `README.md` (English) and `README.zh-CN.md` (Simplified Chinese) in sync when updating user-facing instructions.
4. **Verify before submitting a PR**:
   - `cd usb-proxy && go test -v -race -gcflags=all=-d=checkptr=0 ./...`
   - `cd desktop/src-tauri && cargo check && cargo test`
   - `python3 -m py_compile scripts/*.py`
