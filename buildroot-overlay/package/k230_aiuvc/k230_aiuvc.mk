################################################################################
#
# k230_aiuvc
#
################################################################################

K230_AIUVC_VERSION = 1.2
K230_AIUVC_SITE = $(K230_AIUVC_PKGDIR)
K230_AIUVC_SITE_METHOD = local
K230_AIUVC_DEPENDENCIES = ffmpeg json-c k230_ai_inference k230_ai_models k230_camera uvc-gadget
K230_AIUVC_SDK_VERSION = $(strip $(shell cat $(TOPDIR)/../../VERSION))
K230_AIUVC_SDK_LICENSE = $(TOPDIR)/../../LICENSE
K230_AIUVC_CONF_OPTS = -DAIUVC_BUILD_ID=$(K230_AIUVC_SDK_VERSION)

define K230_AIUVC_BUILD_DEB
	rm -rf $(@D)/deb
	$(INSTALL) -D -m 0755 $(TARGET_DIR)/usr/bin/k230_aiuvc $(@D)/deb/usr/bin/k230_aiuvc
	$(INSTALL) -D -m 0644 $(TARGET_DIR)/etc/k230/aiuvc.json $(@D)/deb/etc/k230/aiuvc.json
	$(INSTALL) -D -m 0644 $(TARGET_DIR)/usr/lib/systemd/system/k230-aiuvc.service \
		$(@D)/deb/usr/lib/systemd/system/k230-aiuvc.service
	$(INSTALL) -D -m 0644 $(K230_AIUVC_SDK_LICENSE) $(@D)/deb/usr/share/doc/k230-aiuvc/sdk-license
	$(INSTALL) -d -m 0755 $(@D)/deb/DEBIAN $(BINARIES_DIR)/deb
	printf '%s\n' '/etc/k230/aiuvc.json' > $(@D)/deb/DEBIAN/conffiles
	printf '%s\n' \
		'Package: k230-aiuvc' \
		'Version: $(K230_AIUVC_VERSION)' \
		'Section: video' \
		'Priority: optional' \
		'Architecture: riscv64' \
		'Depends: libc6, libgcc-s1, libstdc++6, libjson-c5, k230-ai-models (>= 1.0), k230-camera (>= 1.2), k230-ffmpeg, k230-uvc-gadtet (>= 1.2)' \
		'Maintainer: K230 Dev <dev@example.com>' \
		'Description: K230 USB MJPEG camera with object detection' \
		> $(@D)/deb/DEBIAN/control
	dpkg-deb --build --root-owner-group $(@D)/deb $(BINARIES_DIR)/deb/k230-aiuvc.deb
endef

K230_AIUVC_POST_INSTALL_TARGET_HOOKS += K230_AIUVC_BUILD_DEB

$(eval $(cmake-package))
