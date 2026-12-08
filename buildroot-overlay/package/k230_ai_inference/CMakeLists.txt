cmake_minimum_required(VERSION 3.13)
project(k230_ai_inference LANGUAGES CXX)

include(GNUInstallDirs)
find_package(Threads REQUIRED)

add_library(k230_ai_inference STATIC
    src/catalog.cpp
    src/detectors/yolo.cpp
    src/runtime/inference.cpp
)
add_library(k230_ai::inference ALIAS k230_ai_inference)
set_target_properties(k230_ai_inference PROPERTIES EXPORT_NAME inference)
target_compile_features(k230_ai_inference PUBLIC cxx_std_17)
target_include_directories(k230_ai_inference PUBLIC
    $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/include>
    $<INSTALL_INTERFACE:${CMAKE_INSTALL_INCLUDEDIR}>
)
target_link_libraries(k230_ai_inference PRIVATE
    -Wl,--start-group
    Nncase.Runtime.Native nncase.rt_modules.k230 functional_k230 mmz
    -Wl,--end-group
    Threads::Threads
)

install(TARGETS k230_ai_inference EXPORT k230_ai_inference_targets
    ARCHIVE DESTINATION ${CMAKE_INSTALL_LIBDIR})
install(DIRECTORY include/ DESTINATION ${CMAKE_INSTALL_INCLUDEDIR})
install(EXPORT k230_ai_inference_targets NAMESPACE k230_ai::
    DESTINATION ${CMAKE_INSTALL_LIBDIR}/cmake/k230_ai_inference)
install(FILES k230_ai_inferenceConfig.cmake
    DESTINATION ${CMAKE_INSTALL_LIBDIR}/cmake/k230_ai_inference)
