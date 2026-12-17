set -eu
cargo build --locked --target wasm32-unknown-unknown --target-dir target --release
wasm-tools component new target/wasm32-unknown-unknown/release/guest.wasm -o plugin.wasm
