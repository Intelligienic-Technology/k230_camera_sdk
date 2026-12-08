// DirectShow/KS bridge. Match FFmpeg's alternative moniker, even for duplicate display names.
// Build with an x64 MSVC developer prompt; see docs/aiuvc-host.md.
#define NOMINMAX
#include <windows.h>
#include <dshow.h>
#include <ks.h>
#include <ksmedia.h>
#include <ksproxy.h>
#include <vidcap.h>
#include <wrl/client.h>

#include <algorithm>
#include <array>
#include <iomanip>
#include <iostream>
#include <string>

using Microsoft::WRL::ComPtr;
static const GUID CameraSettings =
    {0x3cb7b1a4,0x2f78,0x4e6c,{0x9b,0x8c,0x54,0xaa,0x83,0x71,0xce,0x20}};
using Packet = std::array<unsigned char, 60>;

static HRESULT bind_device(const wchar_t *identifier, IBaseFilter **filter) {
    ComPtr<ICreateDevEnum> devices;
    HRESULT hr = CoCreateInstance(CLSID_SystemDeviceEnum, nullptr, CLSCTX_INPROC_SERVER,
                                  IID_PPV_ARGS(&devices));
    if (FAILED(hr)) return hr;
    ComPtr<IEnumMoniker> list;
    hr = devices->CreateClassEnumerator(CLSID_VideoInputDeviceCategory, &list, 0);
    if (hr != S_OK) return HRESULT_FROM_WIN32(ERROR_NOT_FOUND);
    ComPtr<IBindCtx> ctx;
    hr = CreateBindCtx(0, &ctx);
    if (FAILED(hr)) return hr;
    ComPtr<IMoniker> moniker;
    while (list->Next(1, moniker.ReleaseAndGetAddressOf(), nullptr) == S_OK) {
        LPOLESTR text = nullptr;
        if (FAILED(moniker->GetDisplayName(ctx.Get(), nullptr, &text))) continue;
        std::wstring name(text);
        CoTaskMemFree(text);
        std::replace(name.begin(), name.end(), L':', L'_'); // FFmpeg dshow device identifier
        if (_wcsicmp(name.c_str(), identifier) == 0)
            return moniker->BindToObject(ctx.Get(), nullptr, IID_PPV_ARGS(filter));
    }
    return HRESULT_FROM_WIN32(ERROR_NOT_FOUND);
}

static HRESULT property(IKsControl *control, DWORD id, ULONG flags, Packet &data) {
    KSP_NODE node{};
    node.Property.Set = CameraSettings;
    node.Property.Id = 1;
    node.Property.Flags = flags | KSPROPERTY_TYPE_TOPOLOGY;
    node.NodeId = id;
    ULONG bytes = 0;
    HRESULT hr = control->KsProperty(reinterpret_cast<PKSPROPERTY>(&node), sizeof(node),
                                     data.data(), static_cast<ULONG>(data.size()), &bytes);
    if (SUCCEEDED(hr) && flags == KSPROPERTY_TYPE_GET && bytes != data.size())
        return HRESULT_FROM_WIN32(ERROR_BAD_LENGTH);
    return hr;
}

static int failure(HRESULT hr) {
    std::cout << "Camera USB control failed (HRESULT 0x" << std::hex
              << static_cast<unsigned long>(hr) << ")" << std::endl;
    return 1;
}

static int run(const wchar_t *device) {
    ComPtr<IBaseFilter> filter;
    HRESULT hr = bind_device(device, &filter);
    if (FAILED(hr)) return failure(hr);
    ComPtr<IKsTopologyInfo> topology;
    hr = filter.As(&topology);
    if (FAILED(hr)) return failure(hr);
    DWORD count = 0;
    hr = topology->get_NumNodes(&count);
    if (FAILED(hr)) return failure(hr);
    ComPtr<IKsControl> control;
    DWORD id = 0;
    Packet packet{};
    for (; id < count; ++id) {
        GUID type{};
        if (FAILED(topology->get_NodeType(id, &type)) || type != KSNODETYPE_DEV_SPECIFIC)
            continue;
        if (FAILED(topology->CreateNodeInstance(id, IID_IKsControl,
                reinterpret_cast<void **>(control.ReleaseAndGetAddressOf()))))
            continue;
        if (SUCCEEDED(property(control.Get(), id, KSPROPERTY_TYPE_GET, packet))) break;
    }
    if (id == count) {
        std::cout << "UNSUPPORTED" << std::endl;
        return 0;
    }
    std::cout << "READY" << std::endl;
    std::string line;
    while (std::getline(std::cin, line)) {
        if (line.size() != packet.size()*2) return failure(E_INVALIDARG);
        for (size_t i = 0; i < packet.size(); ++i) {
            auto pair = line.substr(2*i, 2);
            if (pair.find_first_not_of("0123456789abcdefABCDEF") != std::string::npos)
                return failure(E_INVALIDARG);
            packet[i] = static_cast<unsigned char>(std::stoul(pair, nullptr, 16));
        }
        hr = property(control.Get(), id, KSPROPERTY_TYPE_SET, packet);
        if (FAILED(hr)) return failure(hr);
        hr = property(control.Get(), id, KSPROPERTY_TYPE_GET, packet);
        if (FAILED(hr)) return failure(hr);
        for (auto value : packet)
            std::cout << std::hex << std::setw(2) << std::setfill('0') << static_cast<int>(value);
        std::cout << std::endl;
    }
    return 0;
}

int wmain(int argc, wchar_t **argv) {
    if (argc != 2) return failure(E_INVALIDARG);
    HRESULT hr = CoInitializeEx(nullptr, COINIT_MULTITHREADED);
    if (FAILED(hr)) return failure(hr);
    int result = run(argv[1]);
    CoUninitialize();
    return result;
}

