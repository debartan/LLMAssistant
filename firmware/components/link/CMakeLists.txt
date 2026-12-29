idf_component_register(
    SRCS "link.cpp" "wifi.cpp" "tx_queue.cpp" "ble_link.cpp"
    INCLUDE_DIRS "include"
    PRIV_INCLUDE_DIRS "."
    REQUIRES core protocol esp_wifi esp_netif esp_event esp_websocket_client tcp_transport lwip esp_timer esp_ringbuf freertos log bt esp_hw_support nvs_flash
)
target_compile_options(${COMPONENT_LIB} PRIVATE -Wall -Wextra -Wno-missing-field-initializers -Werror)
