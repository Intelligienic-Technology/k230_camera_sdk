################################################################################
#
# k230_ai_models
#
################################################################################

K230_AI_MODELS_VERSION = 1.0
K230_AI_MODELS_SITE = $(K230_AI_MODELS_PKGDIR)/catalog
K230_AI_MODELS_SITE_METHOD = local
K230_AI_MODELS_ADD_TOOLCHAIN_DEPENDENCY = NO
K230_AI_MODELS_ASSETS = $(K230_AI_MODELS_PKGDIR)/../yolo/utils
K230_AI_MODELS_IDS = yolov8n yolo11n yolo26n
K230_AI_MODELS_SDK_LICENSE = $(TOPDIR)/../../LICENSE

define K230_AI_MODELS_INSTALL_FILES
	$(INSTALL) -d -m 0755 $(1)/usr/share/k230-ai/catalog
	$(INSTALL) -d -m 0755 $(1)/usr/share/k230-ai/models
	$(INSTALL) -m 0644 $(addprefix $(@D)/,$(addsuffix .conf,$(K230_AI_MODELS_IDS))) \
		$(1)/usr/share/k230-ai/catalog/
	$(INSTALL) -m 0644 $(addprefix $(K230_AI_MODELS_ASSETS)/,$(addsuffix .kmodel,$(K230_AI_MODELS_IDS))) \
		$(1)/usr/share/k230-ai/models/
	$(INSTALL) -D -m 0644 $(K230_AI_MODELS_ASSETS)/coco_labels.txt \
		$(1)/usr/share/k230-ai/labels/coco.txt
	$(INSTALL) -D -m 0644 $(K230_AI_MODELS_SDK_LICENSE) \
		$(1)/usr/share/doc/k230-ai-models/sdk-license
endef

define K230_AI_MODELS_INSTALL_TARGET_CMDS
	$(call K230_AI_MODELS_INSTALL_FILES,$(TARGET_DIR))
endef

define K230_AI_MODELS_BUILD_DEB
	rm -rf $(@D)/deb
	$(call K230_AI_MODELS_INSTALL_FILES,$(@D)/deb)
	$(INSTALL) -d -m 0755 $(@D)/deb/DEBIAN $(BINARIES_DIR)/deb
	printf '%s\n' \
		'Package: k230-ai-models' \
		'Version: $(K230_AI_MODELS_VERSION)' \
		'Section: video' \
		'Priority: optional' \
		'Architecture: all' \
		'Maintainer: K230 Dev <dev@example.com>' \
		'Description: K230 YOLO models, labels and catalog' \
		> $(@D)/deb/DEBIAN/control
	dpkg-deb --build --root-owner-group $(@D)/deb $(BINARIES_DIR)/deb/k230-ai-models.deb
endef

K230_AI_MODELS_POST_INSTALL_TARGET_HOOKS += K230_AI_MODELS_BUILD_DEB

$(eval $(generic-package))
