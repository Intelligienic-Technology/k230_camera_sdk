cmake_minimum_required(VERSION 3.16)
project(k230_aiuvc LANGUAGES C CXX)
set(AIUVC_BUILD_ID "development" CACHE STRING "SDK build identity")
if(NOT AIUVC_BUILD_ID MATCHES "^[A-Za-z0-9.+_-]+$")
    message(FATAL_ERROR "AIUVC_BUILD_ID must use version characters safe for JSON")
endif()

find_package(k230_ai_inference CONFIG REQUIRED)
find_path(UVC_INCLUDE uvcgadget/vpu-source.h REQUIRED)
find_library(UVC_LIBRARY uvcgadget REQUIRED)
find_library(JSON_C_LIBRARY json-c REQUIRED)
find_path(JSON_C_INCLUDE json-c/json.h REQUIRED)

add_executable(k230_aiuvc
    src/main.cpp
    src/camera/pipeline.cpp
    src/settings/config.cpp
    src/settings/control.cpp
    src/inference_worker/worker.cpp
    src/outputs/metadata.c
    src/outputs/overlay.cpp
)
target_compile_definitions(k230_aiuvc PRIVATE AIUVC_BUILD_ID="${AIUVC_BUILD_ID}")
target_compile_features(k230_aiuvc PRIVATE c_std_11 cxx_std_17)
target_compile_options(k230_aiuvc PRIVATE -Wall -Wextra)
target_include_directories(k230_aiuvc PRIVATE src ${UVC_INCLUDE} ${JSON_C_INCLUDE})
target_link_libraries(k230_aiuvc PRIVATE k230_ai::inference ${UVC_LIBRARY} ${JSON_C_LIBRARY})

install(TARGETS k230_aiuvc RUNTIME DESTINATION bin)
install(FILES files/aiuvc.json DESTINATION /etc/k230)
install(FILES files/k230-aiuvc.service DESTINATION lib/systemd/system)
